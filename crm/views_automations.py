from __future__ import annotations

from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from crm.models_automations import (
    AutomationFlow,
    AutomationRun,
    EmailCampaign,
    ReferralRecord,
)
from crm.permissions import IsCRMManagerOrAdmin, IsCRMTenantMember
from crm.serializers_automations import (
    AutomationFlowSerializer,
    AutomationRunSerializer,
    EmailCampaignSerializer,
    ReferralRecordSerializer,
)
from lead_ops.permissions import get_active_tenant, is_admin_or_hr


def _execute_flow_nodes(run: AutomationRun) -> None:
    logs = list(run.log_json or [])
    for idx, node in enumerate(run.flow.nodes_json or []):
        label = node.get('action') or node.get('type') or f'step_{idx + 1}'
        logs.append({'step': idx + 1, 'action': label, 'status': 'executed', 'at': timezone.now().isoformat()})
    run.log_json = logs
    run.status = 'completed'
    run.save(update_fields=['log_json', 'status', 'updated_at'])


class AutomationFlowViewSet(viewsets.ModelViewSet):
    serializer_class = AutomationFlowSerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        return AutomationFlow.objects.filter(tenant=get_active_tenant(self.request.user))

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))

    @action(detail=True, methods=['post'])
    def trigger(self, request, pk=None):
        flow = self.get_object()
        payload = request.data if isinstance(request.data, dict) else {}
        run = AutomationRun.objects.create(
            tenant=flow.tenant,
            flow=flow,
            payload_json=payload,
            status='pending_approval' if flow.requires_approval else 'running',
        )
        if not flow.requires_approval:
            _execute_flow_nodes(run)
        return Response(AutomationRunSerializer(run).data, status=status.HTTP_201_CREATED)


class AutomationRunViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = AutomationRunSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        qs = AutomationRun.objects.filter(tenant=get_active_tenant(self.request.user)).select_related('flow')
        st = self.request.query_params.get('status')
        if st:
            qs = qs.filter(status=st)
        return qs

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        if not (is_admin_or_hr(request.user) or getattr(request.user, 'role', None) == 'manager'):
            return Response({'detail': 'Manager or admin required.'}, status=status.HTTP_403_FORBIDDEN)
        run = self.get_object()
        if run.status != 'pending_approval':
            return Response({'detail': f'Run is already {run.status}.'}, status=status.HTTP_400_BAD_REQUEST)
        run.approved_by = request.user
        run.approved_at = timezone.now()
        run.save(update_fields=['approved_by', 'approved_at'])
        _execute_flow_nodes(run)
        return Response(AutomationRunSerializer(run).data)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        if not (is_admin_or_hr(request.user) or getattr(request.user, 'role', None) == 'manager'):
            return Response({'detail': 'Manager or admin required.'}, status=status.HTTP_403_FORBIDDEN)
        run = self.get_object()
        if run.status != 'pending_approval':
            return Response({'detail': f'Run is already {run.status}.'}, status=status.HTTP_400_BAD_REQUEST)
        run.status = 'rejected'
        run.approved_by = request.user
        run.approved_at = timezone.now()
        run.save(update_fields=['status', 'approved_by', 'approved_at', 'updated_at'])
        return Response(AutomationRunSerializer(run).data)


class EmailCampaignViewSet(viewsets.ModelViewSet):
    serializer_class = EmailCampaignSerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        return EmailCampaign.objects.filter(tenant=get_active_tenant(self.request.user))

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))


class ReferralRecordViewSet(viewsets.ModelViewSet):
    serializer_class = ReferralRecordSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        return ReferralRecord.objects.filter(
            tenant=get_active_tenant(self.request.user)
        ).select_related('deal', 'referred_by_contact')

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))

    @action(detail=True, methods=['post'], url_path='mark-paid')
    def mark_paid(self, request, pk=None):
        if not (is_admin_or_hr(request.user) or getattr(request.user, 'role', None) == 'manager'):
            return Response({'detail': 'Manager or admin required.'}, status=status.HTTP_403_FORBIDDEN)
        ref = self.get_object()
        ref.status = 'paid'
        ref.paid_at = timezone.now()
        ref.save(update_fields=['status', 'paid_at'])
        return Response(ReferralRecordSerializer(ref).data)
