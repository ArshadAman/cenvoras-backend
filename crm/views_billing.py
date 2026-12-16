from decimal import Decimal

from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from crm.billing_utils import (
    compute_document_totals,
    compute_line_item_totals,
    next_crm_sequence,
    render_agency_invoice_pdf,
    render_agency_quote_pdf,
    split_gst_components,
)
from crm.models import (
    ActivityLog,
    AgencyInvoice,
    AgencyInvoiceItem,
    AgencyPayment,
    AgencyQuote,
)
from crm.permissions import IsCRMTenantMember
from crm.serializers_billing import (
    AgencyInvoiceSerializer,
    AgencyQuoteItemSerializer,
    AgencyQuoteSerializer,
    ConvertQuoteToInvoiceSerializer,
    PublicQuoteResponseSerializer,
    RecordAgencyPaymentSerializer,
)
from lead_ops.permissions import get_active_tenant


class AgencyQuoteViewSet(viewsets.ModelViewSet):
    serializer_class = AgencyQuoteSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        qs = (
            AgencyQuote.objects.filter(tenant=tenant)
            .select_related('deal', 'account', 'contact', 'owner')
            .prefetch_related('items')
        )
        deal_id = self.request.query_params.get('deal')
        if deal_id:
            qs = qs.filter(deal_id=deal_id)
        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)
        return qs

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        owner = serializer.validated_data.get('owner') or self.request.user
        quote = serializer.save(tenant=tenant, owner=owner)
        ActivityLog.objects.create(
            tenant=tenant,
            actor=self.request.user,
            activity_type='quote',
            subject=f"Created quotation {quote.quote_number} ({quote.currency} {quote.total_amount})",
            deal=quote.deal,
            contact=quote.contact,
            account=quote.account,
        )

    @action(detail=True, methods=['post'], url_path='mark-sent')
    def mark_sent(self, request, pk=None):
        quote = self.get_object()
        if quote.status == 'draft':
            quote.status = 'sent'
            quote.save(update_fields=['status', 'updated_at'])
        return Response(AgencyQuoteSerializer(quote, context={'request': request}).data)

    @action(detail=True, methods=['get'])
    def pdf(self, request, pk=None):
        quote = self.get_object()
        pdf_bytes = render_agency_quote_pdf(quote)
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{quote.quote_number}.pdf"'
        return response

    @action(detail=True, methods=['post'], url_path='convert-to-invoice')
    def convert_to_invoice(self, request, pk=None):
        ser = ConvertQuoteToInvoiceSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        tenant = get_active_tenant(request.user)
        pct = ser.validated_data['percentage'] / Decimal('100.00')

        with transaction.atomic():
            quote = get_object_or_404(
                AgencyQuote.objects.select_for_update().prefetch_related('items'),
                id=pk,
                tenant=tenant,
            )
            scaled_items = []
            for item in quote.items.all():
                scaled_price = (item.unit_price * pct).quantize(Decimal('0.01'))
                scaled_items.append({
                    'order': item.order,
                    'name': item.name,
                    'description': item.description,
                    'sac_code': item.sac_code,
                    'billing_unit': item.billing_unit,
                    'quantity': item.quantity,
                    'unit_price': scaled_price,
                    'discount_percent': item.discount_percent,
                    'gst_rate': item.gst_rate,
                })

            totals = compute_document_totals(scaled_items)
            invoice = AgencyInvoice.objects.create(
                tenant=tenant,
                invoice_number=next_crm_sequence(AgencyInvoice, tenant, 'invoice_number', 'INV-CRM'),
                quote=quote,
                deal=quote.deal,
                account=quote.account,
                contact=quote.contact,
                invoice_type=ser.validated_data['invoice_type'],
                milestone_label=ser.validated_data.get('milestone_label', ''),
                due_date=ser.validated_data['due_date'],
                currency=quote.currency,
                subtotal=totals['subtotal'],
                tax_total=totals['tax_total'],
                total_amount=totals['total_amount'],
                balance_due=totals['total_amount'],
                place_of_supply=quote.place_of_supply,
            )

            bulk_items = []
            for item in scaled_items:
                calc = compute_line_item_totals(item)
                bulk_items.append(
                    AgencyInvoiceItem(
                        invoice=invoice,
                        order=item['order'],
                        name=item['name'],
                        description=item['description'],
                        sac_code=item['sac_code'],
                        billing_unit=item['billing_unit'],
                        quantity=item['quantity'],
                        unit_price=item['unit_price'],
                        discount_percent=item['discount_percent'],
                        gst_rate=item['gst_rate'],
                        tax_amount=calc['tax_amount'],
                        line_total=calc['line_total'],
                    )
                )
            AgencyInvoiceItem.objects.bulk_create(bulk_items)

            ActivityLog.objects.create(
                tenant=tenant,
                actor=request.user,
                activity_type='invoice',
                subject=f"Generated invoice {invoice.invoice_number} ({ser.validated_data['percentage']}%) from {quote.quote_number}",
                deal=quote.deal,
                contact=quote.contact,
                account=quote.account,
            )

        return Response(
            AgencyInvoiceSerializer(invoice, context={'request': request}).data,
            status=status.HTTP_201_CREATED,
        )


class AgencyInvoiceViewSet(viewsets.ModelViewSet):
    serializer_class = AgencyInvoiceSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        qs = (
            AgencyInvoice.objects.filter(tenant=tenant)
            .select_related('quote', 'deal', 'account', 'contact')
            .prefetch_related('items', 'payments')
        )
        if self.request.query_params.get('deal'):
            qs = qs.filter(deal_id=self.request.query_params['deal'])
        if self.request.query_params.get('status'):
            qs = qs.filter(status=self.request.query_params['status'])
        return qs

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        inv = serializer.save(tenant=tenant)
        ActivityLog.objects.create(
            tenant=tenant,
            actor=self.request.user,
            activity_type='invoice',
            subject=f"Created invoice {inv.invoice_number} ({inv.currency} {inv.total_amount})",
            deal=inv.deal,
            contact=inv.contact,
            account=inv.account,
        )

    @action(detail=True, methods=['get'])
    def pdf(self, request, pk=None):
        invoice = self.get_object()
        pdf_bytes = render_agency_invoice_pdf(invoice)
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{invoice.invoice_number}.pdf"'
        return response

    @action(detail=True, methods=['post'], url_path='record-payment')
    def record_payment(self, request, pk=None):
        ser = RecordAgencyPaymentSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        tenant = get_active_tenant(request.user)
        amount = ser.validated_data['amount']

        with transaction.atomic():
            invoice = get_object_or_404(
                AgencyInvoice.objects.select_for_update(),
                id=pk,
                tenant=tenant,
            )
            if invoice.status == 'void':
                raise ValidationError({'invoice': 'Cannot record payment on a void invoice.'})
            if amount > invoice.balance_due:
                raise ValidationError({'amount': f'Payment exceeds remaining balance ({invoice.balance_due}).'})

            AgencyPayment.objects.create(
                tenant=tenant,
                invoice=invoice,
                amount=amount,
                payment_date=ser.validated_data['payment_date'],
                method=ser.validated_data['method'],
                reference_number=ser.validated_data.get('reference_number', ''),
                notes=ser.validated_data.get('notes', ''),
            )
            invoice.amount_paid = (invoice.amount_paid or Decimal('0.00')) + amount
            invoice.balance_due = max(Decimal('0.00'), invoice.total_amount - invoice.amount_paid)
            invoice.status = 'paid' if invoice.balance_due == 0 else 'partial'
            invoice.save(update_fields=['amount_paid', 'balance_due', 'status', 'updated_at'])

            ActivityLog.objects.create(
                tenant=tenant,
                actor=request.user,
                activity_type='invoice',
                subject=f"Recorded {invoice.currency} {amount} payment on {invoice.invoice_number}",
                deal=invoice.deal,
                contact=invoice.contact,
                account=invoice.account,
            )

            is_meta_attributed = bool(
                invoice.deal
                and (
                    invoice.deal.source == 'meta_ads'
                    or (isinstance(invoice.deal.custom_data, dict) and invoice.deal.custom_data.get('meta_ads'))
                )
            )
            if is_meta_attributed:
                from crm.tasks_meta import sync_invoice_payment_to_meta_capi_task

                _inv_id = str(invoice.id)
                _amt = str(amount)
                _pay_count = invoice.payments.count()
                transaction.on_commit(
                    lambda: sync_invoice_payment_to_meta_capi_task.delay(_inv_id, _amt, _pay_count)
                )

        return Response(
            AgencyInvoiceSerializer(invoice, context={'request': request}).data,
            status=status.HTTP_200_OK,
        )


class PublicQuoteDetailAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'crm_public'

    def get(self, request, public_token):
        quote = get_object_or_404(
            AgencyQuote.objects.select_related('tenant', 'account', 'contact').prefetch_related('items'),
            public_token=public_token,
        )
        now = timezone.now()
        update_fields = []
        if not quote.viewed_at:
            quote.viewed_at = now
            update_fields.append('viewed_at')
        if quote.status in ('draft', 'sent'):
            quote.status = 'viewed'
            update_fields.append('status')
        if update_fields:
            quote.save(update_fields=update_fields + ['updated_at'])

        gst_split = split_gst_components(
            quote.tax_total,
            getattr(quote.tenant, 'state', ''),
            quote.place_of_supply,
        )
        return Response({
            'quote_number': quote.quote_number,
            'title': quote.title,
            'status': quote.status,
            'issue_date': quote.issue_date,
            'valid_until': quote.valid_until,
            'currency': quote.currency,
            'subtotal': quote.subtotal,
            'discount_amount': quote.discount_amount,
            'tax_total': quote.tax_total,
            'gst_split': gst_split,
            'total_amount': quote.total_amount,
            'terms_and_conditions': quote.terms_and_conditions,
            'business_name': getattr(quote.tenant, 'business_name', None) or quote.tenant.username,
            'business_gstin': getattr(quote.tenant, 'gstin', '') or '',
            'client_name': quote.account.name if quote.account_id else (str(quote.contact) if quote.contact_id else ''),
            'items': AgencyQuoteItemSerializer(quote.items.all(), many=True).data,
        })


class PublicQuoteRespondAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'crm_public'

    def post(self, request, public_token):
        ser = PublicQuoteResponseSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        action_val = ser.validated_data['action']
        note = ser.validated_data.get('note', '')

        with transaction.atomic():
            quote = get_object_or_404(
                AgencyQuote.objects.select_for_update(),
                public_token=public_token,
            )
            quote.status = 'accepted' if action_val == 'accept' else 'rejected'
            quote.responded_at = timezone.now()
            quote.client_response_note = note
            quote.save(update_fields=['status', 'responded_at', 'client_response_note', 'updated_at'])

            ActivityLog.objects.create(
                tenant=quote.tenant,
                activity_type='quote',
                subject=f"Client {quote.status} quotation {quote.quote_number}",
                body=note,
                deal=quote.deal,
                contact=quote.contact,
                account=quote.account,
            )

        return Response(
            {'quote_number': quote.quote_number, 'status': quote.status, 'responded_at': quote.responded_at},
            status=status.HTTP_200_OK,
        )
