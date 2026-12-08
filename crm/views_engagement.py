from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID

from django.db.models import Q
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from crm.models import ActivityLog, Deal, Task
from crm.permissions import IsCRMTenantMember
from crm.serializers_engagement import ActivityLogSerializer, TaskSerializer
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
