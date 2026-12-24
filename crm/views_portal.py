from __future__ import annotations

import csv
import hashlib
import json
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import quote_plus

from django.db import transaction
from django.db.models import DecimalField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from crm.billing_utils import next_crm_sequence
from crm.models_billing import AgencyInvoice, AgencyInvoiceItem, AgencyPayment, AgencyQuote
from crm.models_core import Contact, Deal
from crm.models_engagement import ActivityLog, Task
from crm.models_helpdesk import KBArticle, Ticket, TicketComment
from crm.views_helpdesk import _compute_sla_deadlines
from crm.models_portal import (
    DEFAULT_VISIBLE_SECTIONS,
    AssetCollection,
    ClientApproval,
    ClientPortalOTP,
    ClientPortalSession,
    ClientPortalSettings,
    DealExpense,
    PromoCode,
    ProposalSignature,
    QuotePaymentSchedule,
    generate_otp_code,
    generate_portal_token,
    hash_secret,
)
from crm.permissions import IsCRMManagerOrAdmin, IsCRMTenantMember
from crm.serializers_portal import (
    AssetCollectionSerializer,
    ClientApprovalSerializer,
    ClientPortalSettingsSerializer,
    DealExpenseSerializer,
    PromoCodeSerializer,
    ProposalSignatureSerializer,
)
from lead_ops.permissions import get_active_tenant, is_admin_or_hr

TWO_PLACES = Decimal('0.01')


def _q2(val: Decimal) -> Decimal:
    return val.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _client_ip(request) -> str | None:
    xff = request.META.get('HTTP_X_FORWARDED_FOR')
    if xff:
        return xff.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR')


def _get_portal_session(request, portal_settings: ClientPortalSettings) -> ClientPortalSession | None:
    auth_header = request.headers.get('X-Portal-Token') or ''
    if not auth_header:
        bearer = request.headers.get('Authorization', '')
        if bearer.lower().startswith('portal '):
            auth_header = bearer[7:].strip()
    if not auth_header:
        return None
    tok_hash = hash_secret(auth_header)
    sess = (
        ClientPortalSession.objects.select_related('contact', 'account')
        .filter(tenant=portal_settings.tenant, token_hash=tok_hash)
        .first()
    )
    if sess and sess.is_valid:
        return sess
    return None


def _compute_interactive_quote_totals(
    quote: AgencyQuote,
    selected_package_id: str | None = None,
    selected_addon_ids: list[str] | None = None,
) -> dict:
    """Server-authoritative GST calculation for interactive packages + add-ons."""
    selected_addon_set = set(selected_addon_ids or [])
    packages_cfg = quote.packages_json if isinstance(quote.packages_json, list) else []

    chosen_package = None
    chosen_addons = []

    if packages_cfg:
        for entry in packages_cfg:
            if not isinstance(entry, dict):
                continue
            eid = str(entry.get('id', ''))
            kind = entry.get('kind', 'package')
            if kind == 'package' and selected_package_id and eid == str(selected_package_id):
                chosen_package = entry
            elif kind == 'addon' and eid in selected_addon_set:
                chosen_addons.append(entry)

    subtotal = Decimal(str(quote.subtotal or 0))
    tax_total = Decimal(str(quote.tax_total or 0))

    if chosen_package is not None:
        pkg_price = Decimal(str(chosen_package.get('price', 0) or 0))
        pkg_gst = Decimal(str(chosen_package.get('gst_rate', 18) or 0))
        subtotal = pkg_price
        tax_total = _q2(pkg_price * pkg_gst / Decimal('100'))

    for addon in chosen_addons:
        a_price = Decimal(str(addon.get('price', 0) or 0))
        a_gst = Decimal(str(addon.get('gst_rate', 18) or 0))
        subtotal += a_price
        tax_total += _q2(a_price * a_gst / Decimal('100'))

    subtotal = _q2(subtotal)
    tax_total = _q2(tax_total)
    total_amount = _q2(subtotal + tax_total)

    return {
        'subtotal': subtotal,
        'tax_total': tax_total,
        'total_amount': total_amount,
        'selected_package': chosen_package,
        'selected_addons': chosen_addons,
    }


def _compute_quote_sha256(quote: AgencyQuote, selected_options: dict) -> str:
    payload = {
        'quote_id': str(quote.id),
        'quote_number': quote.quote_number,
        'title': quote.title,
        'terms': quote.terms_and_conditions,
        'sections': quote.sections_json,
        'selected_options': selected_options,
    }
    raw = json.dumps(payload, sort_keys=True, default=str).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _create_deposit_invoice_for_quote(quote: AgencyQuote, total_amount: Decimal) -> AgencyInvoice | None:
    """Spawn a due-on-signature deposit AgencyInvoice from QuotePaymentSchedule or deposit_on_sign_percent."""
    schedule = quote.payment_schedules.filter(
        due_rule='on_signature',
        generated_invoice__isnull=True,
    ).order_by('order', 'id').first()

    deposit_amount = None
    label = 'Booking Deposit'
    if schedule is not None:
        label = schedule.label
        if schedule.amount is not None:
            deposit_amount = _q2(Decimal(str(schedule.amount)))
        elif schedule.percent is not None:
            deposit_amount = _q2(total_amount * Decimal(str(schedule.percent)) / Decimal('100'))
    elif quote.deposit_on_sign_percent:
        pct = Decimal(str(quote.deposit_on_sign_percent))
        label = f'Deposit ({pct}%)'
        deposit_amount = _q2(total_amount * pct / Decimal('100'))

    if deposit_amount is None or deposit_amount <= Decimal('0'):
        return None

    inv_number = next_crm_sequence(AgencyInvoice, quote.tenant, 'invoice_number', 'INV-CRM')
    today = timezone.localdate()
    inv = AgencyInvoice.objects.create(
        tenant=quote.tenant,
        invoice_number=inv_number,
        quote=quote,
        deal=quote.deal,
        account=quote.account,
        contact=quote.contact,
        invoice_type='milestone_advance',
        milestone_label=label,
        status='sent',
        issue_date=today,
        due_date=today,
        currency=quote.currency,
        subtotal=deposit_amount,
        tax_total=Decimal('0.00'),
        total_amount=deposit_amount,
        amount_paid=Decimal('0.00'),
        balance_due=deposit_amount,
        place_of_supply=quote.place_of_supply,
        notes=f'Auto-generated on signature of {quote.quote_number}.',
    )
    AgencyInvoiceItem.objects.create(
        invoice=inv,
        order=0,
        name=f'{label} - {quote.title}',
        quantity=Decimal('1.00'),
        unit_price=deposit_amount,
        gst_rate=Decimal('0.00'),
        tax_amount=Decimal('0.00'),
        line_total=deposit_amount,
    )
    if schedule is not None:
        schedule.generated_invoice = inv
        schedule.save(update_fields=['generated_invoice'])
    return inv


def _build_upi_qr_payload(vpa: str, payee_name: str, amount: Decimal, note: str) -> str:
    return (
        f"upi://pay?pa={quote_plus(vpa)}"
        f"&pn={quote_plus(payee_name or 'Cenvora')}"
        f"&am={_q2(amount)}"
        f"&cu=INR"
        f"&tn={quote_plus(note)}"
    )


class PortalOTPThrottle(AnonRateThrottle):
    rate = '10/hour'


class ClientPortalSettingsAPIView(APIView):
    permission_classes = [IsCRMManagerOrAdmin]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        default_slug = f'portal-{str(tenant.id)[:8]}'
        portal, _ = ClientPortalSettings.objects.get_or_create(
            tenant=tenant,
            defaults={
                'slug': default_slug,
                'brand_name': getattr(tenant, 'business_name', '') or getattr(tenant, 'username', ''),
                'visible_sections': dict(DEFAULT_VISIBLE_SECTIONS),
            },
        )
        return Response(ClientPortalSettingsSerializer(portal).data)

    def patch(self, request):
        tenant = get_active_tenant(request.user)
        default_slug = f'portal-{str(tenant.id)[:8]}'
        portal, _ = ClientPortalSettings.objects.get_or_create(
            tenant=tenant,
            defaults={'slug': default_slug},
        )
        serializer = ClientPortalSettingsSerializer(portal, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class PortalRequestOTPAPIView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PortalOTPThrottle]

    def post(self, request, slug: str):
        portal = get_object_or_404(ClientPortalSettings, slug=slug, is_enabled=True)
        channel = (request.data.get('channel') or 'email').strip().lower()
        destination = (request.data.get('destination') or '').strip()

        if channel not in ('email', 'whatsapp') or not destination:
            return Response(
                {'detail': 'Valid channel (email/whatsapp) and destination are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if channel == 'whatsapp' and not portal.enable_whatsapp_otp:
            return Response(
                {'detail': 'WhatsApp OTP is not enabled for this portal.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        contact_qs = Contact.objects.filter(tenant=portal.tenant)
        if channel == 'email':
            contact = contact_qs.filter(email__iexact=destination).first()
        else:
            contact = contact_qs.filter(
                Q(whatsapp_number=destination) | Q(phone=destination)
            ).first()

        # Always return generic 200 to prevent contact enumeration.
        if not contact:
            return Response({'status': 'sent', 'detail': 'If matching, a 6-digit code was sent.'})

        code = generate_otp_code()
        ClientPortalOTP.objects.create(
            tenant=portal.tenant,
            contact=contact,
            channel=channel,
            destination=destination,
            code_hash=hash_secret(code),
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        # System delivery via AhaSend/WhatsApp can be hooked here via Celery task.
        return Response({'status': 'sent', 'detail': 'If matching, a 6-digit code was sent.'})


class PortalVerifyOTPAPIView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PortalOTPThrottle]

    def post(self, request, slug: str):
        portal = get_object_or_404(ClientPortalSettings, slug=slug, is_enabled=True)
        destination = (request.data.get('destination') or '').strip()
        code = (request.data.get('code') or '').strip()

        if not destination or not code:
            return Response(
                {'detail': 'destination and code are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            otp = (
                ClientPortalOTP.objects.select_for_update()
                .select_related('contact')
                .filter(
                    tenant=portal.tenant,
                    destination__iexact=destination,
                    consumed_at__isnull=True,
                )
                .order_by('-created_at')
                .first()
            )
            if not otp or otp.is_expired or otp.attempts >= otp.max_attempts:
                return Response(
                    {'detail': 'Invalid or expired code.'},
                    status=status.HTTP_401_UNAUTHORIZED,
                )

            if otp.code_hash != hash_secret(code):
                otp.attempts += 1
                otp.save(update_fields=['attempts'])
                return Response(
                    {'detail': 'Invalid or expired code.'},
                    status=status.HTTP_401_UNAUTHORIZED,
                )

            otp.consumed_at = timezone.now()
            otp.save(update_fields=['consumed_at'])

            raw_token = generate_portal_token()
            session = ClientPortalSession.objects.create(
                tenant=portal.tenant,
                contact=otp.contact,
                account=otp.contact.account,
                token_hash=hash_secret(raw_token),
                expires_at=timezone.now() + timedelta(days=7),
                ip_address=_client_ip(request),
            )

        return Response(
            {
                'portal_token': raw_token,
                'expires_at': session.expires_at,
                'contact': {
                    'id': str(otp.contact.id),
                    'name': str(otp.contact),
                    'email': otp.contact.email,
                },
            }
        )


class PortalSummaryAPIView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request, slug: str):
        portal = get_object_or_404(ClientPortalSettings, slug=slug, is_enabled=True)
        session = _get_portal_session(request, portal)
        if not session:
            return Response({'detail': 'Portal authentication required.'}, status=status.HTTP_401_UNAUTHORIZED)

        sections = portal.visible_sections or DEFAULT_VISIBLE_SECTIONS
        scope_q = Q(contact=session.contact)
        if session.account_id:
            scope_q |= Q(account_id=session.account_id)

        payload = {
            'branding': {
                'brand_name': portal.brand_name,
                'logo_url': portal.logo_url,
                'primary_color': portal.primary_color,
                'welcome_message': portal.welcome_message,
                'enable_tips': portal.enable_tips,
                'payment_provider': portal.payment_provider,
            },
            'visible_sections': sections,
            'contact': {
                'id': str(session.contact.id),
                'name': str(session.contact),
                'email': session.contact.email,
            },
        }

        if sections.get('proposals') or sections.get('contracts'):
            quotes = AgencyQuote.objects.filter(tenant=portal.tenant).filter(scope_q).order_by('-created_at')
            payload['proposals'] = [
                {
                    'id': str(q.id),
                    'quote_number': q.quote_number,
                    'title': q.title,
                    'status': q.status,
                    'total_amount': str(q.total_amount),
                    'public_token': q.public_token,
                    'requires_signature': q.requires_signature,
                }
                for q in quotes
            ]

        if sections.get('invoices'):
            invoices = AgencyInvoice.objects.filter(tenant=portal.tenant).filter(scope_q).order_by('-created_at')
            payload['invoices'] = [
                {
                    'id': str(inv.id),
                    'invoice_number': inv.invoice_number,
                    'milestone_label': inv.milestone_label,
                    'status': inv.status,
                    'due_date': inv.due_date,
                    'total_amount': str(inv.total_amount),
                    'balance_due': str(inv.balance_due),
                    'payment_link_url': inv.payment_link_url,
                }
                for inv in invoices
            ]

        if sections.get('approvals'):
            deal_scope_q = Q(primary_contact=session.contact)
            if session.account_id:
                deal_scope_q |= Q(account_id=session.account_id)
            deal_ids = Deal.objects.filter(tenant=portal.tenant).filter(deal_scope_q).values_list('id', flat=True)
            approvals = ClientApproval.objects.filter(
                tenant=portal.tenant,
                deal_id__in=deal_ids,
            ).order_by('-created_at')
            payload['approvals'] = ClientApprovalSerializer(approvals, many=True).data

        if sections.get('tasks') or sections.get('meetings'):
            tasks = Task.objects.filter(tenant=portal.tenant, contact=session.contact).order_by('due_at')
            payload['tasks'] = [
                {
                    'id': str(t.id),
                    'title': t.title,
                    'task_type': t.task_type,
                    'status': t.status,
                    'due_at': t.due_at,
                }
                for t in tasks
            ]

        # Support tickets (strictly scoped to contact/account, internal notes NEVER included)
        tickets = (
            Ticket.objects.filter(tenant=portal.tenant)
            .filter(scope_q)
            .prefetch_related('comments')
            .order_by('-created_at')
        )
        payload['tickets'] = [
            {
                'id': str(t.id),
                'ticket_number': t.ticket_number,
                'subject': t.subject,
                'description': t.description,
                'priority': t.priority,
                'status': t.status,
                'created_at': t.created_at,
                'comments': [
                    {
                        'id': str(c.id),
                        'body': c.body,
                        'author': 'Support' if c.author_user_id else str(session.contact),
                        'created_at': c.created_at,
                    }
                    for c in t.comments.all()
                    if not c.is_internal
                ],
            }
            for t in tickets
        ]
        kb = KBArticle.objects.filter(tenant=portal.tenant, is_public=True).order_by('category', 'title')
        payload['kb_articles'] = [
            {'id': str(a.id), 'title': a.title, 'slug': a.slug, 'category': a.category, 'body': a.body}
            for a in kb
        ]

        return Response(payload)


class PortalTicketCreateAPIView(APIView):
    """Allow an authenticated portal client to submit a support ticket."""

    permission_classes = [permissions.AllowAny]

    def post(self, request, slug: str):
        portal = get_object_or_404(ClientPortalSettings, slug=slug, is_enabled=True)
        session = _get_portal_session(request, portal)
        if not session:
            return Response({'detail': 'Portal authentication required.'}, status=status.HTTP_401_UNAUTHORIZED)

        subject = (request.data.get('subject') or '').strip()
        description = (request.data.get('description') or '').strip()
        priority = (request.data.get('priority') or 'medium').strip()
        if priority not in ('low', 'medium', 'high', 'urgent'):
            priority = 'medium'
        if not subject:
            return Response({'detail': 'subject is required.'}, status=status.HTTP_400_BAD_REQUEST)

        fr_due, res_due = _compute_sla_deadlines(portal.tenant, priority)
        ticket_number = next_crm_sequence(Ticket, portal.tenant, 'ticket_number', 'TKT')
        ticket = Ticket.objects.create(
            tenant=portal.tenant,
            ticket_number=ticket_number,
            account=session.account,
            contact=session.contact,
            subject=subject,
            description=description,
            priority=priority,
            status='open',
            first_response_due_at=fr_due,
            resolution_due_at=res_due,
        )
        return Response(
            {
                'id': str(ticket.id),
                'ticket_number': ticket.ticket_number,
                'subject': ticket.subject,
                'status': ticket.status,
                'priority': ticket.priority,
            },
            status=status.HTTP_201_CREATED,
        )


class PortalTicketReplyAPIView(APIView):
    """Allow an authenticated portal client to reply to their own support ticket."""

    permission_classes = [permissions.AllowAny]

    def post(self, request, slug: str, ticket_id):
        portal = get_object_or_404(ClientPortalSettings, slug=slug, is_enabled=True)
        session = _get_portal_session(request, portal)
        if not session:
            return Response({'detail': 'Portal authentication required.'}, status=status.HTTP_401_UNAUTHORIZED)

        body = (request.data.get('body') or '').strip()
        if not body:
            return Response({'detail': 'Reply body is required.'}, status=status.HTTP_400_BAD_REQUEST)

        scope_q = Q(contact=session.contact)
        if session.account_id:
            scope_q |= Q(account_id=session.account_id)

        ticket = Ticket.objects.filter(id=ticket_id, tenant=portal.tenant).filter(scope_q).first()
        if not ticket:
            return Response({'detail': 'Ticket not found.'}, status=status.HTTP_404_NOT_FOUND)

        comment = TicketComment.objects.create(
            tenant=portal.tenant,
            ticket=ticket,
            author_contact=session.contact,
            body=body,
            is_internal=False,
        )
        if ticket.status == 'pending':
            ticket.status = 'open'
            ticket.save(update_fields=['status', 'updated_at'])
        return Response(
            {'id': str(comment.id), 'body': comment.body, 'created_at': comment.created_at},
            status=status.HTTP_201_CREATED,
        )


class PortalApprovalDecideAPIView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request, slug: str, approval_id):
        portal = get_object_or_404(ClientPortalSettings, slug=slug, is_enabled=True)
        session = _get_portal_session(request, portal)
        if not session:
            return Response({'detail': 'Portal authentication required.'}, status=status.HTTP_401_UNAUTHORIZED)

        decision = (request.data.get('status') or '').strip()
        comment = (request.data.get('client_comment') or '').strip()
        if decision not in ('approved', 'changes_requested'):
            return Response(
                {'detail': 'status must be approved or changes_requested.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        scope_q = Q(deal__primary_contact=session.contact)
        if session.account_id:
            scope_q |= Q(deal__account_id=session.account_id)

        approval = get_object_or_404(
            ClientApproval.objects.select_related('deal'),
            id=approval_id,
            tenant=portal.tenant,
        )
        # Strict ownership check
        if not ClientApproval.objects.filter(id=approval.id).filter(scope_q).exists():
            return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

        approval.status = decision
        approval.client_comment = comment
        approval.decided_at = timezone.now()
        approval.save(update_fields=['status', 'client_comment', 'decided_at', 'updated_at'])

        ActivityLog.objects.create(
            tenant=portal.tenant,
            deal=approval.deal,
            contact=session.contact,
            activity_type='note',
            subject=f'Client {decision.replace("_", " ")} deliverable: {approval.title}',
            body=comment,
            metadata={'approval_id': str(approval.id), 'decision': decision},
        )
        return Response(ClientApprovalSerializer(approval).data)


class PublicQuotePreviewTotalAPIView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request, public_token: str):
        quote = get_object_or_404(AgencyQuote, public_token=public_token)
        totals = _compute_interactive_quote_totals(
            quote,
            selected_package_id=request.data.get('selected_package_id'),
            selected_addon_ids=request.data.get('selected_addon_ids') or [],
        )
        return Response(
            {
                'currency': quote.currency,
                'subtotal': str(totals['subtotal']),
                'tax_total': str(totals['tax_total']),
                'total_amount': str(totals['total_amount']),
                'selected_package': totals['selected_package'],
                'selected_addons': totals['selected_addons'],
            }
        )


class PublicQuoteSignAPIView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request, public_token: str):
        signer_name = (request.data.get('signer_name') or '').strip()
        signer_email = (request.data.get('signer_email') or '').strip()
        signature_type = (request.data.get('signature_type') or 'typed').strip()
        signature_data = (request.data.get('signature_data') or '').strip()
        consent_text = (request.data.get('consent_text') or '').strip()
        consent_accepted = bool(request.data.get('consent_accepted', False))

        if not signer_name or not signer_email or not signature_data or not consent_accepted:
            return Response(
                {'detail': 'signer_name, signer_email, signature_data, and consent_accepted=true are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if signature_type not in ('drawn', 'typed'):
            return Response({'detail': 'Invalid signature_type.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            quote = get_object_or_404(
                AgencyQuote.objects.select_for_update(),
                public_token=public_token,
            )
            if ProposalSignature.objects.filter(quote=quote).exists():
                return Response(
                    {'detail': 'This proposal has already been signed.'},
                    status=status.HTTP_409_CONFLICT,
                )
            if quote.status in ('rejected', 'expired'):
                return Response(
                    {'detail': f'Cannot sign a {quote.status} proposal.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            selected_package_id = request.data.get('selected_package_id')
            selected_addon_ids = request.data.get('selected_addon_ids') or []
            totals = _compute_interactive_quote_totals(
                quote,
                selected_package_id=selected_package_id,
                selected_addon_ids=selected_addon_ids,
            )
            selected_options = {
                'selected_package': totals['selected_package'],
                'selected_addons': totals['selected_addons'],
                'subtotal': str(totals['subtotal']),
                'tax_total': str(totals['tax_total']),
                'total_amount': str(totals['total_amount']),
            }
            doc_sha256 = _compute_quote_sha256(quote, selected_options)

            sig = ProposalSignature.objects.create(
                tenant=quote.tenant,
                quote=quote,
                signer_name=signer_name,
                signer_email=signer_email,
                signature_type=signature_type,
                signature_data=signature_data,
                selected_options_json=selected_options,
                consent_text=consent_text or 'I agree to the terms and electronically sign this proposal.',
                ip_address=_client_ip(request),
                user_agent=(request.META.get('HTTP_USER_AGENT') or '')[:500],
                document_sha256=doc_sha256,
            )

            quote.subtotal = totals['subtotal']
            quote.tax_total = totals['tax_total']
            quote.total_amount = totals['total_amount']
            quote.status = 'accepted'
            quote.responded_at = timezone.now()
            quote.save(update_fields=['subtotal', 'tax_total', 'total_amount', 'status', 'responded_at', 'updated_at'])

            deposit_invoice = _create_deposit_invoice_for_quote(quote, totals['total_amount'])

            ActivityLog.objects.create(
                tenant=quote.tenant,
                deal=quote.deal,
                account=quote.account,
                contact=quote.contact,
                activity_type='quote',
                subject=f'Proposal {quote.quote_number} signed by {signer_name}',
                body=f'E-signed electronically ({signature_type}) by {signer_email}.',
                metadata={'signature_id': str(sig.id), 'sha256': doc_sha256},
            )

        from crm.views_automations import dispatch_automation_event
        dispatch_automation_event(
            quote.tenant,
            'proposal.signed',
            {
                'quote_id': str(quote.id),
                'deal_id': str(quote.deal_id) if quote.deal_id else None,
                'contact_id': str(quote.contact_id) if quote.contact_id else None,
            },
        )

        return Response(
            {
                'signature': ProposalSignatureSerializer(sig).data,
                'deposit_invoice': (
                    {
                        'id': str(deposit_invoice.id),
                        'invoice_number': deposit_invoice.invoice_number,
                        'total_amount': str(deposit_invoice.total_amount),
                        'balance_due': str(deposit_invoice.balance_due),
                    }
                    if deposit_invoice
                    else None
                ),
            },
            status=status.HTTP_201_CREATED,
        )


class PublicInvoiceApplyPromoAPIView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request, invoice_id):
        raw_code = (request.data.get('code') or '').strip().upper()
        if not raw_code:
            return Response({'detail': 'Promo code is required.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            inv = get_object_or_404(AgencyInvoice.objects.select_for_update(), id=invoice_id)
            if inv.status in ('paid', 'void'):
                return Response({'detail': 'Cannot apply promo to a paid or void invoice.'}, status=status.HTTP_400_BAD_REQUEST)

            promo = PromoCode.objects.select_for_update().filter(
                tenant=inv.tenant,
                code=raw_code,
                is_active=True,
            ).first()
            if not promo:
                return Response({'detail': 'Invalid promo code.'}, status=status.HTTP_404_NOT_FOUND)
            if promo.valid_until and promo.valid_until < timezone.localdate():
                return Response({'detail': 'Promo code has expired.'}, status=status.HTTP_400_BAD_REQUEST)
            if promo.max_uses is not None and promo.used_count >= promo.max_uses:
                return Response({'detail': 'Promo code usage limit reached.'}, status=status.HTTP_400_BAD_REQUEST)

            base_total = _q2(inv.subtotal + inv.tax_total)
            if promo.discount_type == 'percent':
                discount = _q2(base_total * promo.value / Decimal('100'))
            else:
                discount = _q2(min(base_total, promo.value))

            inv.promo_code = promo
            inv.promo_discount_amount = discount
            inv.total_amount = _q2(max(Decimal('0.00'), base_total - discount + inv.tip_amount))
            inv.balance_due = _q2(max(Decimal('0.00'), inv.total_amount - inv.amount_paid))
            inv.save(update_fields=['promo_code', 'promo_discount_amount', 'total_amount', 'balance_due', 'updated_at'])

            promo.used_count += 1
            promo.save(update_fields=['used_count', 'updated_at'])

        return Response(
            {
                'invoice_id': str(inv.id),
                'promo_code': promo.code,
                'promo_discount_amount': str(inv.promo_discount_amount),
                'total_amount': str(inv.total_amount),
                'balance_due': str(inv.balance_due),
            }
        )


class PublicInvoiceCheckoutAPIView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request, invoice_id):
        tip_raw = request.data.get('tip_amount', 0)
        try:
            tip_amount = _q2(Decimal(str(tip_raw or 0)))
        except Exception:
            return Response({'detail': 'Invalid tip_amount.'}, status=status.HTTP_400_BAD_REQUEST)
        if tip_amount < Decimal('0'):
            return Response({'detail': 'tip_amount cannot be negative.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            inv = get_object_or_404(AgencyInvoice.objects.select_for_update(), id=invoice_id)
            if inv.status in ('paid', 'void'):
                return Response({'detail': 'Invoice is already settled.'}, status=status.HTTP_400_BAD_REQUEST)

            portal = ClientPortalSettings.objects.filter(tenant=inv.tenant).first()
            if tip_amount > 0 and (not portal or not portal.enable_tips):
                return Response({'detail': 'Tips are not enabled for this merchant.'}, status=status.HTTP_400_BAD_REQUEST)

            base_total = _q2(inv.subtotal + inv.tax_total - inv.promo_discount_amount)
            inv.tip_amount = tip_amount
            inv.total_amount = _q2(max(Decimal('0.00'), base_total + tip_amount))
            inv.balance_due = _q2(max(Decimal('0.00'), inv.total_amount - inv.amount_paid))

            provider = portal.payment_provider if portal else 'upi_qr'
            order_id = inv.gateway_order_id or f'crm_{inv.invoice_number}_{str(inv.id)[:8]}'
            inv.gateway_order_id = order_id

            response_data = {
                'invoice_id': str(inv.id),
                'order_id': order_id,
                'provider': provider,
                'amount_due': str(inv.balance_due),
                'currency': inv.currency,
            }

            if provider == 'upi_qr' and portal and portal.upi_vpa:
                upi_url = _build_upi_qr_payload(
                    portal.upi_vpa,
                    portal.upi_payee_name or portal.brand_name,
                    inv.balance_due,
                    inv.invoice_number,
                )
                inv.upi_qr_payload = upi_url
                response_data['upi_qr_payload'] = upi_url
            elif provider in ('cashfree', 'razorpay'):
                response_data['payment_link_url'] = inv.payment_link_url

            inv.save(update_fields=['tip_amount', 'total_amount', 'balance_due', 'gateway_order_id', 'upi_qr_payload', 'updated_at'])

        return Response(response_data)


class PaymentWebhookAPIView(APIView):
    """Idempotent payment webhook for Cashfree/Razorpay recording AgencyPayment."""

    permission_classes = [permissions.AllowAny]

    def post(self, request, provider: str, tenant_slug: str):
        portal = get_object_or_404(ClientPortalSettings, slug=tenant_slug)
        order_id = (request.data.get('order_id') or '').strip()
        reference_number = (request.data.get('reference_number') or request.data.get('payment_id') or '').strip()
        raw_amount = request.data.get('amount')

        if not order_id or not reference_number or raw_amount is None:
            return Response(
                {'detail': 'order_id, reference_number, and amount are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        amount = _q2(Decimal(str(raw_amount)))
        if amount <= Decimal('0'):
            return Response({'detail': 'Invalid payment amount.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            inv = get_object_or_404(
                AgencyInvoice.objects.select_for_update(),
                tenant=portal.tenant,
                gateway_order_id=order_id,
            )
            # Idempotency: ignore duplicate reference numbers for this invoice.
            existing = AgencyPayment.objects.filter(
                tenant=portal.tenant,
                invoice=inv,
                reference_number=reference_number,
            ).first()
            if existing:
                return Response({'status': 'duplicate_ignored', 'payment_id': str(existing.id)})

            method = 'cashfree' if provider == 'cashfree' else 'upi'
            payment = AgencyPayment.objects.create(
                tenant=portal.tenant,
                invoice=inv,
                amount=amount,
                method=method,
                reference_number=reference_number,
                notes=f'Webhook confirmed via {provider}.',
            )
            inv.amount_paid = _q2(inv.amount_paid + amount)
            inv.balance_due = _q2(max(Decimal('0.00'), inv.total_amount - inv.amount_paid))
            inv.status = 'paid' if inv.balance_due <= Decimal('0.00') else 'partial'
            inv.save(update_fields=['amount_paid', 'balance_due', 'status', 'updated_at'])

            ActivityLog.objects.create(
                tenant=portal.tenant,
                deal=inv.deal,
                account=inv.account,
                contact=inv.contact,
                activity_type='invoice',
                subject=f'Online payment {inv.currency} {amount} received for {inv.invoice_number}',
                body=f'Confirmed via {provider} (ref: {reference_number}).',
                metadata={'payment_id': str(payment.id), 'provider': provider, 'reference': reference_number},
            )

        return Response({'status': 'recorded', 'payment_id': str(payment.id), 'invoice_status': inv.status})


class PromoCodeViewSet(viewsets.ModelViewSet):
    serializer_class = PromoCodeSerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        return PromoCode.objects.filter(tenant=get_active_tenant(self.request.user))

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))


class AssetCollectionViewSet(viewsets.ModelViewSet):
    serializer_class = AssetCollectionSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        return AssetCollection.objects.filter(tenant=get_active_tenant(self.request.user))

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))


class ClientApprovalViewSet(viewsets.ModelViewSet):
    serializer_class = ClientApprovalSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        qs = ClientApproval.objects.filter(tenant=get_active_tenant(self.request.user)).select_related('deal', 'collection')
        deal_id = self.request.query_params.get('deal')
        if deal_id:
            qs = qs.filter(deal_id=deal_id)
        return qs

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))


class DealExpenseViewSet(viewsets.ModelViewSet):
    serializer_class = DealExpenseSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        qs = DealExpense.objects.filter(tenant=get_active_tenant(self.request.user)).select_related('deal')
        deal_id = self.request.query_params.get('deal')
        if deal_id:
            qs = qs.filter(deal_id=deal_id)
        return qs

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user), created_by=self.request.user)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        if not (is_admin_or_hr(request.user) or getattr(request.user, 'role', None) == 'manager'):
            return Response({'detail': 'Manager or admin required.'}, status=status.HTTP_403_FORBIDDEN)
        expense = self.get_object()
        expense.approval_status = 'approved'
        expense.approved_by = request.user
        expense.approved_at = timezone.now()
        expense.save(update_fields=['approval_status', 'approved_by', 'approved_at', 'updated_at'])
        return Response(DealExpenseSerializer(expense).data)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        if not (is_admin_or_hr(request.user) or getattr(request.user, 'role', None) == 'manager'):
            return Response({'detail': 'Manager or admin required.'}, status=status.HTTP_403_FORBIDDEN)
        expense = self.get_object()
        expense.approval_status = 'rejected'
        expense.approved_by = request.user
        expense.approved_at = timezone.now()
        expense.save(update_fields=['approval_status', 'approved_by', 'approved_at', 'updated_at'])
        return Response(DealExpenseSerializer(expense).data)


class DealProfitReportAPIView(APIView):
    """Per-deal revenue, approved vs pending expenses, and net profit report (+ CSV export)."""

    permission_classes = [IsCRMTenantMember]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        revenue_sq = (
            AgencyInvoice.objects.filter(tenant=tenant, deal_id=OuterRef('pk'))
            .exclude(status='void')
            .values('deal_id')
            .annotate(total=Sum('amount_paid'))
            .values('total')[:1]
        )
        approved_exp_sq = (
            DealExpense.objects.filter(tenant=tenant, deal_id=OuterRef('pk'), approval_status='approved')
            .values('deal_id')
            .annotate(total=Sum('amount'))
            .values('total')[:1]
        )
        pending_exp_sq = (
            DealExpense.objects.filter(tenant=tenant, deal_id=OuterRef('pk'), approval_status='pending')
            .values('deal_id')
            .annotate(total=Sum('amount'))
            .values('total')[:1]
        )
        deals = Deal.objects.filter(tenant=tenant).annotate(
            revenue=Coalesce(
                Subquery(revenue_sq, output_field=DecimalField(max_digits=14, decimal_places=2)),
                Value(Decimal('0.00')),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
            approved_expenses=Coalesce(
                Subquery(approved_exp_sq, output_field=DecimalField(max_digits=14, decimal_places=2)),
                Value(Decimal('0.00')),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
            pending_expenses=Coalesce(
                Subquery(pending_exp_sq, output_field=DecimalField(max_digits=14, decimal_places=2)),
                Value(Decimal('0.00')),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
        ).order_by('-created_at')

        rows = []
        total_revenue = Decimal('0.00')
        total_approved = Decimal('0.00')
        total_pending = Decimal('0.00')

        for d in deals:
            rev = _q2(d.revenue)
            app_exp = _q2(d.approved_expenses)
            pend_exp = _q2(d.pending_expenses)
            net_profit = _q2(rev - app_exp)
            total_revenue += rev
            total_approved += app_exp
            total_pending += pend_exp
            rows.append(
                {
                    'deal_id': str(d.id),
                    'title': d.title,
                    'revenue': str(rev),
                    'approved_expenses': str(app_exp),
                    'pending_expenses': str(pend_exp),
                    'net_profit': str(net_profit),
                }
            )

        if request.query_params.get('export') == 'csv':
            resp = HttpResponse(content_type='text/csv')
            resp['Content-Disposition'] = 'attachment; filename="deal-profit-report.csv"'
            writer = csv.writer(resp)
            writer.writerow(['Deal ID', 'Title', 'Revenue', 'Approved Expenses', 'Pending Expenses', 'Net Profit'])
            for r in rows:
                writer.writerow([r['deal_id'], r['title'], r['revenue'], r['approved_expenses'], r['pending_expenses'], r['net_profit']])
            writer.writerow(['TOTAL', '', str(_q2(total_revenue)), str(_q2(total_approved)), str(_q2(total_pending)), str(_q2(total_revenue - total_approved))])
            return resp

        return Response(
            {
                'rows': rows,
                'totals': {
                    'revenue': str(_q2(total_revenue)),
                    'approved_expenses': str(_q2(total_approved)),
                    'pending_expenses': str(_q2(total_pending)),
                    'net_profit': str(_q2(total_revenue - total_approved)),
                },
            }
        )
