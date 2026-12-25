from __future__ import annotations

import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from crm.billing_utils import next_crm_sequence
from crm.models_core import Contact
from crm.models_engagement import ActivityLog
from crm.models_helpdesk import (
    ChannelAccount,
    Conversation,
    KBArticle,
    Message,
    SLAPolicy,
    Ticket,
    TicketComment,
)
from crm.models_portal import ClientPortalSettings
from crm.permissions import IsCRMManagerOrAdmin, IsCRMTenantMember
from crm.serializers_helpdesk import (
    ChannelAccountSerializer,
    ConversationListSerializer,
    ConversationSerializer,
    KBArticleSerializer,
    MessageSerializer,
    SLAPolicySerializer,
    TicketCommentSerializer,
    TicketSerializer,
)
from lead_ops.permissions import get_active_tenant

logger = logging.getLogger(__name__)

DEFAULT_SLA_MINUTES = {
    'urgent': (15, 240),
    'high': (30, 480),
    'medium': (60, 1440),
    'low': (240, 2880),
}


def _find_or_create_contact(tenant, email: str = '', phone: str = '', name: str = '') -> Contact | None:
    if not email and not phone:
        return None
    qs = Contact.objects.filter(tenant=tenant)
    contact = None
    if email:
        contact = qs.filter(email__iexact=email).first()
    if not contact and phone:
        contact = qs.filter(Q(phone=phone) | Q(whatsapp_number=phone)).first()
    if not contact:
        parts = (name or 'Website Visitor').strip().split(' ', 1)
        contact = Contact.objects.create(
            tenant=tenant,
            first_name=parts[0],
            last_name=parts[1] if len(parts) > 1 else '',
            email=email,
            phone=phone,
            whatsapp_number=phone,
            source='inbox',
        )
    return contact


def _ingest_inbound_message(
    tenant,
    channel: str,
    body: str,
    *,
    channel_account: ChannelAccount | None = None,
    external_thread_id: str = '',
    external_message_id: str = '',
    subject: str = '',
    sender_email: str = '',
    sender_phone: str = '',
    sender_name: str = '',
) -> tuple[Conversation, Message, bool]:
    """Idempotent inbound message normalizer across Email/WhatsApp/IG/FB/Live Chat."""
    with transaction.atomic():
        contact = _find_or_create_contact(tenant, email=sender_email, phone=sender_phone, name=sender_name)
        conv = None
        if external_thread_id:
            conv = Conversation.objects.select_for_update().filter(
                tenant=tenant,
                channel=channel,
                external_thread_id=external_thread_id,
            ).first()
        if not conv and contact:
            conv = Conversation.objects.select_for_update().filter(
                tenant=tenant,
                channel=channel,
                contact=contact,
                status='open',
            ).first()
        if not conv:
            conv = Conversation.objects.create(
                tenant=tenant,
                channel_account=channel_account,
                channel=channel,
                external_thread_id=external_thread_id,
                contact=contact,
                subject=subject or f'{channel.title()} conversation',
                status='open',
            )

        if external_message_id:
            existing = Message.objects.filter(
                conversation=conv,
                external_message_id=external_message_id,
            ).first()
            if existing:
                return conv, existing, True

        now = timezone.now()
        msg = Message.objects.create(
            tenant=tenant,
            conversation=conv,
            direction='inbound',
            body=body,
            external_message_id=external_message_id,
            delivery_status='received',
            sent_at=now,
        )
        conv.unread_count += 1
        conv.last_message_preview = body[:250]
        conv.last_message_at = now
        conv.status = 'open'
        conv.save(update_fields=['unread_count', 'last_message_preview', 'last_message_at', 'status', 'updated_at'])

        ActivityLog.objects.create(
            tenant=tenant,
            contact=contact,
            activity_type='whatsapp' if channel == 'whatsapp' else ('email' if channel == 'email' else 'note'),
            subject=f'Inbound {channel.replace("_", " ")} message',
            body=body[:500],
            metadata={'conversation_id': str(conv.id), 'message_id': str(msg.id)},
        )
        return conv, msg, False


def _compute_sla_deadlines(tenant, priority: str, now=None):
    base = now or timezone.now()
    policy = SLAPolicy.objects.filter(tenant=tenant, priority=priority).first()
    if policy:
        fr_min, res_min = policy.first_response_minutes, policy.resolution_minutes
    else:
        fr_min, res_min = DEFAULT_SLA_MINUTES.get(priority, (60, 1440))
    return base + timedelta(minutes=fr_min), base + timedelta(minutes=res_min)


class ChannelAccountViewSet(viewsets.ModelViewSet):
    serializer_class = ChannelAccountSerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        return ChannelAccount.objects.filter(tenant=get_active_tenant(self.request.user))

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))

    @action(detail=True, methods=['post'])
    def sync(self, request, pk=None):
        """Pull recent Messenger/Instagram conversations from Meta Graph API into Unified Inbox."""
        import json as _json
        import requests as _requests

        ch = self.get_object()
        if ch.channel == 'whatsapp':
            return Response({
                'status': 'webhook_only',
                'synced': 0,
                'detail': 'WhatsApp Business Cloud API does not expose past chat history via Graph API; new messages arrive automatically via webhook.',
            })
        if ch.channel not in ('messenger', 'instagram'):
            return Response({'status': 'skipped', 'synced': 0, 'detail': f'Sync not supported for {ch.channel}.'})

        raw_creds = ch.get_credentials()
        try:
            creds = _json.loads(raw_creds) if raw_creds else {}
        except Exception:
            creds = {}
        token = creds.get('page_access_token') or creds.get('access_token') or ''
        if not token or not ch.identifier:
            return Response(
                {'detail': 'Missing Page ID or access token on this channel.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        platform = 'instagram' if ch.channel == 'instagram' else 'messenger'
        try:
            resp = _requests.get(
                f'https://graph.facebook.com/v21.0/{ch.identifier}/conversations',
                params={
                    'platform': platform,
                    'fields': 'id,messages.limit(20){id,message,from,created_time}',
                    'limit': 25,
                    'access_token': token,
                },
                timeout=15,
            )
            data = resp.json()
        except Exception as exc:
            return Response({'detail': f'Meta API request failed: {exc}'}, status=status.HTTP_502_BAD_GATEWAY)

        if resp.status_code >= 400 or 'error' in data:
            err_msg = (data.get('error') or {}).get('message') or 'Meta API returned an error.'
            return Response({'detail': err_msg}, status=status.HTTP_502_BAD_GATEWAY)

        synced = 0
        raw_threads = data.get('data') or []
        messages_seen = 0
        already_synced = 0
        for conv_item in raw_threads:
            ext_thread_id = str(conv_item.get('id') or '')
            msgs = ((conv_item.get('messages') or {}).get('data')) or []
            for m in reversed(msgs):
                text = (m.get('message') or '').strip()
                if not text:
                    continue
                messages_seen += 1
                sender = m.get('from') or {}
                sender_id = str(sender.get('id') or '')
                sender_name = str(sender.get('name') or f'{ch.channel.title()} User')
                ext_msg_id = str(m.get('id') or '')
                _, _, dup = _ingest_inbound_message(
                    ch.tenant,
                    ch.channel,
                    text,
                    channel_account=ch,
                    external_thread_id=ext_thread_id,
                    external_message_id=ext_msg_id,
                    sender_name=sender_name if sender_id != ch.identifier else f'{ch.name} (Page)',
                )
                if dup:
                    already_synced += 1
                else:
                    synced += 1

        detail = ''
        if len(raw_threads) == 0 and ch.channel == 'instagram':
            detail = (
                'Meta returned 0 Instagram threads for this Page. Check: '
                '(1) Instagram Settings → Messages → Connected tools → Allow access to messages is ON, '
                '(2) the DM is in Primary/General (not Message Requests), and '
                '(3) this Facebook Page is linked to that Instagram Business account.'
            )

        return Response({
            'status': 'synced',
            'synced': synced,
            'channel': ch.channel,
            'threads_returned': len(raw_threads),
            'messages_seen': messages_seen,
            'already_synced': already_synced,
            'ig_account_id': (ch.config_json or {}).get('ig_account_id', ''),
            'detail': detail,
        })


class ConversationViewSet(viewsets.ModelViewSet):
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        qs = Conversation.objects.filter(tenant=get_active_tenant(self.request.user)).select_related('contact')
        channel = self.request.query_params.get('channel')
        if channel:
            qs = qs.filter(channel=channel)
        conv_status = self.request.query_params.get('status')
        if conv_status:
            qs = qs.filter(status=conv_status)
        return qs

    def get_serializer_class(self):
        if self.action == 'list':
            return ConversationListSerializer
        return ConversationSerializer

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))

    @action(detail=True, methods=['post'])
    def reply(self, request, pk=None):
        conv = self.get_object()
        body = (request.data.get('body') or '').strip()
        if not body:
            return Response({'detail': 'Message body is required.'}, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()
        with transaction.atomic():
            msg = Message.objects.create(
                tenant=conv.tenant,
                conversation=conv,
                sender_user=request.user,
                direction='outbound',
                body=body,
                delivery_status='sent',
                sent_at=now,
            )
            conv.last_message_preview = body[:250]
            conv.last_message_at = now
            conv.unread_count = 0
            conv.save(update_fields=['last_message_preview', 'last_message_at', 'unread_count', 'updated_at'])

            # Record first_responded_at on any linked open tickets awaiting first response.
            open_tickets = Ticket.objects.filter(
                tenant=conv.tenant,
                conversation=conv,
                first_responded_at__isnull=True,
            )
            for t in open_tickets:
                t.first_responded_at = now
                if t.first_response_due_at and now > t.first_response_due_at:
                    t.sla_breached = True
                t.save(update_fields=['first_responded_at', 'sla_breached', 'updated_at'])

        return Response(MessageSerializer(msg).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='mark-read')
    def mark_read(self, request, pk=None):
        conv = self.get_object()
        conv.unread_count = 0
        conv.save(update_fields=['unread_count', 'updated_at'])
        return Response({'status': 'read'})


class SLAPolicyViewSet(viewsets.ModelViewSet):
    serializer_class = SLAPolicySerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        return SLAPolicy.objects.filter(tenant=get_active_tenant(self.request.user))

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))


class TicketViewSet(viewsets.ModelViewSet):
    serializer_class = TicketSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        qs = Ticket.objects.filter(tenant=get_active_tenant(self.request.user)).select_related('contact')
        t_status = self.request.query_params.get('status')
        if t_status:
            qs = qs.filter(status=t_status)
        priority = self.request.query_params.get('priority')
        if priority:
            qs = qs.filter(priority=priority)
        q = (self.request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(subject__icontains=q) | Q(ticket_number__icontains=q) | Q(description__icontains=q))
        return qs

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        priority = serializer.validated_data.get('priority', 'medium')
        fr_due, res_due = _compute_sla_deadlines(tenant, priority)
        ticket_number = next_crm_sequence(Ticket, tenant, 'ticket_number', 'TKT')
        ticket = serializer.save(
            tenant=tenant,
            ticket_number=ticket_number,
            first_response_due_at=fr_due,
            resolution_due_at=res_due,
        )
        from crm.views_automations import dispatch_automation_event
        dispatch_automation_event(
            tenant,
            'ticket.created',
            {
                'ticket_id': str(ticket.id),
                'contact_id': str(ticket.contact_id) if ticket.contact_id else None,
            },
        )

    @action(detail=True, methods=['post'])
    def resolve(self, request, pk=None):
        ticket = self.get_object()
        now = timezone.now()
        ticket.status = 'resolved'
        ticket.resolved_at = now
        if ticket.resolution_due_at and now > ticket.resolution_due_at:
            ticket.sla_breached = True
        ticket.save(update_fields=['status', 'resolved_at', 'sla_breached', 'updated_at'])
        return Response(TicketSerializer(ticket).data)

    @action(detail=True, methods=['get', 'post'])
    def comments(self, request, pk=None):
        ticket = self.get_object()
        if request.method == 'GET':
            qs = ticket.comments.select_related('author_user', 'author_contact')
            return Response(TicketCommentSerializer(qs, many=True).data)

        body = (request.data.get('body') or '').strip()
        is_internal = bool(request.data.get('is_internal', False))
        if not body:
            return Response({'detail': 'Comment body is required.'}, status=status.HTTP_400_BAD_REQUEST)

        comment = TicketComment.objects.create(
            tenant=ticket.tenant,
            ticket=ticket,
            author_user=request.user,
            body=body,
            is_internal=is_internal,
        )
        # Public staff reply satisfies first_responded_at SLA
        if not is_internal and ticket.first_responded_at is None:
            now = timezone.now()
            ticket.first_responded_at = now
            if ticket.first_response_due_at and now > ticket.first_response_due_at:
                ticket.sla_breached = True
            ticket.save(update_fields=['first_responded_at', 'sla_breached', 'updated_at'])
        return Response(TicketCommentSerializer(comment).data, status=status.HTTP_201_CREATED)


class KBArticleViewSet(viewsets.ModelViewSet):
    serializer_class = KBArticleSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        qs = KBArticle.objects.filter(tenant=get_active_tenant(self.request.user))
        q = (self.request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(body__icontains=q) | Q(category__icontains=q))
        return qs

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user), created_by=self.request.user)


class InboxWebhookAPIView(APIView):
    """Idempotent omnichannel inbound webhook (Email / WhatsApp / IG / FB Messenger)."""

    permission_classes = [permissions.AllowAny]

    def post(self, request, channel: str, tenant_slug: str):
        valid_channels = {c[0] for c in ChannelAccount.CHANNEL_CHOICES}
        if channel not in valid_channels:
            return Response({'detail': 'Unsupported channel.'}, status=status.HTTP_400_BAD_REQUEST)

        portal = get_object_or_404(ClientPortalSettings, slug=tenant_slug)
        body = (request.data.get('body') or request.data.get('text') or '').strip()
        if not body:
            return Response({'detail': 'Message body is required.'}, status=status.HTTP_400_BAD_REQUEST)

        conv, msg, duplicate = _ingest_inbound_message(
            portal.tenant,
            channel,
            body,
            external_thread_id=(request.data.get('external_thread_id') or '').strip(),
            external_message_id=(request.data.get('external_message_id') or '').strip(),
            subject=(request.data.get('subject') or '').strip(),
            sender_email=(request.data.get('sender_email') or '').strip(),
            sender_phone=(request.data.get('sender_phone') or '').strip(),
            sender_name=(request.data.get('sender_name') or '').strip(),
        )
        return Response(
            {
                'status': 'duplicate_ignored' if duplicate else 'ingested',
                'conversation_id': str(conv.id),
                'message_id': str(msg.id),
            },
            status=status.HTTP_200_OK if duplicate else status.HTTP_201_CREATED,
        )


class PublicLiveChatMessageAPIView(APIView):
    """Embeddable Web Live Chat widget endpoint authenticated by ChannelAccount.widget_key."""

    permission_classes = [permissions.AllowAny]

    def post(self, request, widget_key: str):
        ch = get_object_or_404(ChannelAccount, widget_key=widget_key, is_active=True)
        body = (request.data.get('body') or '').strip()
        if not body:
            return Response({'detail': 'Message body is required.'}, status=status.HTTP_400_BAD_REQUEST)

        conv, msg, _ = _ingest_inbound_message(
            ch.tenant,
            'live_chat',
            body,
            channel_account=ch,
            external_thread_id=(request.data.get('session_id') or '').strip(),
            sender_email=(request.data.get('email') or '').strip(),
            sender_phone=(request.data.get('phone') or '').strip(),
            sender_name=(request.data.get('name') or 'Website Visitor').strip(),
            subject='Live Chat',
        )
        return Response(
            {'conversation_id': str(conv.id), 'message_id': str(msg.id)},
            status=status.HTTP_201_CREATED,
        )


class PublicKBListAPIView(APIView):
    """Public Knowledge Base articles endpoint for a tenant's Client Portal / Help Center."""

    permission_classes = [permissions.AllowAny]

    def get(self, request, portal_slug: str):
        portal = get_object_or_404(ClientPortalSettings, slug=portal_slug, is_enabled=True)
        qs = KBArticle.objects.filter(tenant=portal.tenant, is_public=True)
        q = (request.query_params.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(body__icontains=q) | Q(category__icontains=q))
        return Response(KBArticleSerializer(qs, many=True).data)


class SharedMetaInboxWebhookAPIView(APIView):
    """Single shared Meta webhook routing Messenger/IG DMs to the right tenant by page_id."""

    permission_classes = [permissions.AllowAny]

    def get(self, request):
        import os
        from django.http import HttpResponse

        mode = request.query_params.get('hub.mode')
        token = request.query_params.get('hub.verify_token')
        challenge = request.query_params.get('hub.challenge', '')
        expected = os.environ.get('META_WEBHOOK_VERIFY_TOKEN', '').strip()
        if mode == 'subscribe' and expected and token == expected:
            return HttpResponse(challenge, content_type='text/plain', status=200)
        return Response({'detail': 'Webhook verification failed.'}, status=status.HTTP_403_FORBIDDEN)

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        obj_type = str(data.get('object') or '').lower()
        obj_channel = 'instagram' if obj_type == 'instagram' else ('messenger' if obj_type == 'page' else '')
        ingested = 0
        for entry in data.get('entry') or []:
            entry_id = str(entry.get('id') or '')
            events = list(entry.get('messaging') or []) + list(entry.get('standby') or [])
            for event in events:
                msg_obj = event.get('message') or {}
                if msg_obj.get('is_echo'):
                    continue
                text = (msg_obj.get('text') or '').strip()
                if not text:
                    continue
                sender_id = str((event.get('sender') or {}).get('id') or '')
                recipient_id = str((event.get('recipient') or {}).get('id') or entry_id)
                base_qs = ChannelAccount.objects.filter(is_active=True).filter(
                    Q(identifier=recipient_id)
                    | Q(config_json__ig_account_id=recipient_id)
                    | Q(config_json__page_id=recipient_id)
                )
                ch = (base_qs.filter(channel=obj_channel).first() if obj_channel else None) or base_qs.first()
                if not ch:
                    logger.warning('SharedMetaInboxWebhook: no ChannelAccount for recipient_id=%s object=%s', recipient_id, obj_type)
                    continue
                _ingest_inbound_message(
                    ch.tenant,
                    ch.channel,
                    text,
                    channel_account=ch,
                    external_thread_id=sender_id,
                    external_message_id=str(msg_obj.get('mid') or ''),
                    sender_name=f'{ch.channel.title()} User {sender_id[-4:]}',
                )
                ingested += 1
        return Response({'status': 'ok', 'ingested': ingested}, status=status.HTTP_200_OK)
