from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import quote
from uuid import UUID

from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from crm.models import (
    ActivityLog,
    CallScript,
    Contact,
    Deal,
    MessageTemplate,
    Task,
)
from crm.permissions import IsCRMManagerOrAdmin, IsCRMTenantMember
from crm.serializers_engagement import (
    ActivityLogSerializer,
    CallScriptSerializer,
    LogOutreachSerializer,
    MessageTemplateSerializer,
    TaskSerializer,
    TemplateRenderPreviewSerializer,
)
from crm.tasks import send_crm_whatsapp_task
from crm.template_utils import render_template_text
from lead_ops.models import Lead
from lead_ops.permissions import get_active_tenant


def encode_activity_cursor(created_at: datetime, obj_id: UUID) -> str:
    return f"{created_at.isoformat()}__{obj_id}"


def decode_activity_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        ts_str, id_str = cursor.split('__', 1)
        return datetime.fromisoformat(ts_str), UUID(id_str)
    except (ValueError, TypeError):
        raise ValidationError({'cursor': 'Invalid pagination cursor.'})


class ActivityLogViewSet(viewsets.ModelViewSet):
    serializer_class = ActivityLogSerializer
    permission_classes = [IsCRMTenantMember]
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        qs = ActivityLog.objects.filter(tenant=tenant).select_related('actor')
        params = self.request.query_params
        for field in ('deal', 'contact', 'account', 'lead'):
            if params.get(field):
                qs = qs.filter(**{f'{field}_id': params[field]})
        if params.get('activity_type'):
            qs = qs.filter(activity_type=params['activity_type'])
        if params.get('pinned') in ('1', 'true', 'True'):
            qs = qs.filter(is_pinned=True)
        return qs.order_by('-created_at', '-id')

    def list(self, request, *args, **kwargs):
        qs = self.get_queryset()
        cursor = request.query_params.get('cursor')
        if cursor:
            cursor_dt, cursor_id = decode_activity_cursor(cursor)
            qs = qs.filter(
                Q(created_at__lt=cursor_dt)
                | Q(created_at=cursor_dt, id__lt=cursor_id)
            )
        try:
            limit = min(max(int(request.query_params.get('limit', 25)), 1), 100)
        except ValueError:
            limit = 25

        items = list(qs[: limit + 1])
        has_more = len(items) > limit
        page = items[:limit]
        next_cursor = (
            encode_activity_cursor(page[-1].created_at, page[-1].id)
            if has_more and page
            else None
        )
        ser = self.get_serializer(page, many=True)
        return Response({'results': ser.data, 'next_cursor': next_cursor})

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        act = serializer.save(tenant=tenant, actor=self.request.user)
        if act.deal_id:
            Deal.objects.filter(id=act.deal_id, tenant=tenant).update(
                last_activity_at=timezone.now(),
                is_rotten=False,
            )

    @action(detail=True, methods=['post'], url_path='toggle-pin')
    def toggle_pin(self, request, pk=None):
        act = self.get_object()
        act.is_pinned = not act.is_pinned
        act.save(update_fields=['is_pinned'])
        return Response(self.get_serializer(act).data)


class TaskViewSet(viewsets.ModelViewSet):
    serializer_class = TaskSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        qs = Task.objects.filter(tenant=tenant).select_related(
            'assigned_to',
            'assigned_employee',
            'lead',
            'contact',
            'account',
            'deal',
        )
        params = self.request.query_params
        assigned_to = params.get('assigned_to')
        if assigned_to == 'me':
            qs = qs.filter(assigned_to=self.request.user)
        elif assigned_to:
            qs = qs.filter(assigned_to_id=assigned_to)
        if params.get('status'):
            qs = qs.filter(status=params['status'])
        if params.get('task_type'):
            qs = qs.filter(task_type=params['task_type'])
        for field in ('deal', 'contact', 'account', 'lead'):
            if params.get(field):
                qs = qs.filter(**{f'{field}_id': params[field]})
        return qs

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        assigned_to = serializer.validated_data.get('assigned_to') or self.request.user
        serializer.save(tenant=tenant, assigned_to=assigned_to)

    @action(detail=False, methods=['get'])
    def agenda(self, request):
        now = timezone.now()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        tomorrow_start = today_start + timedelta(days=1)

        qs = self.get_queryset().filter(status__in=['pending', 'in_progress']).order_by('due_at')
        overdue, today, upcoming = [], [], []
        for task in qs[:200]:
            if task.due_at < now and task.due_at < today_start:
                overdue.append(task)
            elif task.due_at < now:
                overdue.append(task)
            elif task.due_at < tomorrow_start:
                today.append(task)
            else:
                upcoming.append(task)

        return Response({
            'overdue': TaskSerializer(overdue, many=True).data,
            'today': TaskSerializer(today, many=True).data,
            'upcoming': TaskSerializer(upcoming, many=True).data,
        })

    @action(detail=True, methods=['post'])
    def complete(self, request, pk=None):
        task = self.get_object()
        if task.status != 'completed':
            task.status = 'completed'
            task.completed_at = timezone.now()
            task.save(update_fields=['status', 'completed_at'])

            ActivityLog.objects.create(
                tenant=task.tenant,
                actor=request.user,
                activity_type='task_done',
                subject=f"Completed task: {task.title}",
                lead=task.lead,
                contact=task.contact,
                account=task.account,
                deal=task.deal,
            )
            if task.deal_id:
                Deal.objects.filter(id=task.deal_id, tenant=task.tenant).update(
                    last_activity_at=timezone.now(),
                    is_rotten=False,
                )
        return Response(TaskSerializer(task).data, status=status.HTTP_200_OK)


class CallScriptViewSet(viewsets.ModelViewSet):
    serializer_class = CallScriptSerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        qs = CallScript.objects.filter(tenant=tenant).select_related('campaign')
        if self.request.query_params.get('campaign'):
            qs = qs.filter(campaign_id=self.request.query_params['campaign'])
        return qs

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        serializer.save(tenant=tenant)


class MessageTemplateViewSet(viewsets.ModelViewSet):
    serializer_class = MessageTemplateSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        qs = MessageTemplate.objects.filter(tenant=tenant)
        if self.request.query_params.get('channel'):
            qs = qs.filter(channel=self.request.query_params['channel'])
        return qs

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        serializer.save(tenant=tenant)

    @action(detail=True, methods=['post'], url_path='render-preview')
    def render_preview(self, request, pk=None):
        template = self.get_object()
        ser = TemplateRenderPreviewSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        tenant = get_active_tenant(request.user)

        contact = None
        deal = None
        lead = None
        if ser.validated_data.get('contact_id'):
            contact = get_object_or_404(Contact, id=ser.validated_data['contact_id'], tenant=tenant, is_deleted=False)
        if ser.validated_data.get('deal_id'):
            deal = get_object_or_404(Deal.objects.select_related('primary_contact'), id=ser.validated_data['deal_id'], tenant=tenant, is_deleted=False)
            contact = contact or deal.primary_contact
        if ser.validated_data.get('lead_id'):
            lead = get_object_or_404(Lead, id=ser.validated_data['lead_id'], campaign__group__tenant=tenant)

        context = {
            'tenant': {'business_name': getattr(tenant, 'business_name', None) or tenant.username},
            'owner': {'name': request.user.get_full_name() or request.user.username},
            'contact': {
                'first_name': getattr(contact, 'first_name', '') if contact else '',
                'last_name': getattr(contact, 'last_name', '') if contact else '',
                'email': getattr(contact, 'email', '') if contact else '',
                'phone': getattr(contact, 'phone', '') if contact else '',
            },
            'deal': {
                'title': getattr(deal, 'title', '') if deal else '',
                'value': str(getattr(deal, 'value', '')) if deal else '',
            },
            'lead': {
                'name': getattr(lead, 'name', '') if lead else '',
                'company': getattr(lead, 'company', '') if lead else '',
            },
        }
        subject = render_template_text(template.subject, context)
        body = render_template_text(template.body, context)

        email = (contact.email if contact else '') or (lead.email if lead else '')
        phone = (contact.whatsapp_number or contact.phone if contact else '') or (lead.phone if lead else '')
        digits = ''.join(ch for ch in (phone or '') if ch.isdigit())

        mailto_url = f"mailto:{email}?subject={quote(subject)}&body={quote(body)}" if email else ''
        whatsapp_url = f"https://wa.me/{digits}?text={quote(body)}" if digits else ''

        return Response({
            'subject': subject,
            'body': body,
            'mailto_url': mailto_url,
            'whatsapp_url': whatsapp_url,
        })


class LogOutreachAPIView(APIView):
    """Log template-based Email (mailto/copy) or WhatsApp outreach to 360 timeline."""

    permission_classes = [IsCRMTenantMember]

    def post(self, request):
        ser = LogOutreachSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        tenant = get_active_tenant(request.user)

        now = timezone.now()
        subject = data.get('subject') or f"{data['channel'].title()} outreach"
        act = ActivityLog.objects.create(
            tenant=tenant,
            actor=request.user,
            activity_type=data['channel'],
            subject=subject,
            body=data['body'],
            metadata={
                'template_id': str(data['template_id']) if data.get('template_id') else None,
                'delivery_mode': 'whatsapp_api' if (data['channel'] == 'whatsapp' and data.get('send_via_api')) else 'template_client',
            },
            contact_id=data.get('contact_id'),
            deal_id=data.get('deal_id'),
            lead_id=data.get('lead_id'),
            account_id=data.get('account_id'),
        )

        if data.get('contact_id'):
            Contact.objects.filter(id=data['contact_id'], tenant=tenant).update(last_contacted_at=now)
        if data.get('deal_id'):
            Deal.objects.filter(id=data['deal_id'], tenant=tenant).update(last_activity_at=now, is_rotten=False)

        if data['channel'] == 'whatsapp' and data.get('send_via_api') and data.get('contact_id'):
            contact = Contact.objects.filter(id=data['contact_id'], tenant=tenant).only('phone', 'whatsapp_number').first()
            phone = (contact.whatsapp_number or contact.phone) if contact else ''
            if phone:
                send_crm_whatsapp_task.delay(str(tenant.id), str(act.id), phone, data['body'])

        return Response(ActivityLogSerializer(act).data, status=status.HTTP_201_CREATED)
