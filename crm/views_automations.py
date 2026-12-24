from __future__ import annotations

import csv
from datetime import timedelta
from decimal import Decimal

from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from crm.billing_utils import next_crm_sequence
from crm.models_automations import (
    AutomationFlow,
    AutomationRun,
    EmailCampaign,
    ReferralRecord,
)
from crm.models_core import Contact, Deal
from crm.models_engagement import ActivityLog, Task
from crm.models_helpdesk import Ticket
from crm.permissions import IsCRMManagerOrAdmin, IsCRMTenantMember
from crm.serializers_automations import (
    AutomationFlowSerializer,
    AutomationRunSerializer,
    EmailCampaignSerializer,
    ReferralRecordSerializer,
)
from lead_ops.permissions import get_active_tenant, is_admin_or_hr


def _execute_flow_nodes(run: AutomationRun) -> None:
    """Execute real CRM actions defined in flow.nodes_json and record step logs."""
    logs = list(run.log_json or [])
    payload = run.payload_json or {}
    tenant = run.tenant

    deal = Deal.objects.filter(tenant=tenant, id=payload['deal_id']).first() if payload.get('deal_id') else None
    contact = Contact.objects.filter(tenant=tenant, id=payload['contact_id']).first() if payload.get('contact_id') else None

    try:
        for idx, node in enumerate(run.flow.nodes_json or []):
            action_type = (node.get('action') or node.get('type') or '').strip()
            title = (node.get('title') or f'{run.flow.name} — Step {idx + 1}').strip()
            result_info = {}

            if action_type == 'create_task':
                due_hours = int(node.get('due_hours') or 24)
                task = Task.objects.create(
                    tenant=tenant,
                    title=title,
                    task_type='follow_up',
                    status='pending',
                    due_at=timezone.now() + timedelta(hours=due_hours),
                    deal=deal,
                    contact=contact,
                )
                result_info = {'task_id': str(task.id)}
            elif action_type == 'log_activity':
                act = ActivityLog.objects.create(
                    tenant=tenant,
                    deal=deal,
                    contact=contact,
                    activity_type='system',
                    subject=title,
                    body=node.get('body') or f'Automated by flow: {run.flow.name}',
                    metadata={'automation_run_id': str(run.id)},
                )
                result_info = {'activity_id': str(act.id)}
            elif action_type == 'create_ticket':
                tkt_num = next_crm_sequence(Ticket, tenant, 'ticket_number', 'TKT')
                tkt = Ticket.objects.create(
                    tenant=tenant,
                    ticket_number=tkt_num,
                    contact=contact,
                    subject=title,
                    description=node.get('body') or f'Auto-created by {run.flow.name}',
                    priority=node.get('priority') or 'medium',
                    status='open',
                    first_response_due_at=timezone.now() + timedelta(minutes=60),
                    resolution_due_at=timezone.now() + timedelta(hours=24),
                )
                result_info = {'ticket_id': str(tkt.id), 'ticket_number': tkt_num}

            logs.append({
                'step': idx + 1,
                'action': action_type or 'log',
                'title': title,
                'status': 'executed',
                'result': result_info,
                'at': timezone.now().isoformat(),
            })
        run.log_json = logs
        run.status = 'completed'
        run.save(update_fields=['log_json', 'status', 'updated_at'])
    except Exception as exc:
        logs.append({'step': len(logs) + 1, 'status': 'failed', 'error': str(exc), 'at': timezone.now().isoformat()})
        run.log_json = logs
        run.status = 'failed'
        run.save(update_fields=['log_json', 'status', 'updated_at'])


def dispatch_automation_event(tenant, event_name: str, payload: dict | None = None) -> list[AutomationRun]:
    """Trigger all active AutomationFlows subscribed to event_name (non-fatal helper)."""
    runs = []
    flows = AutomationFlow.objects.filter(tenant=tenant, trigger_event=event_name, is_active=True)
    for flow in flows:
        run = AutomationRun.objects.create(
            tenant=tenant,
            flow=flow,
            payload_json=payload or {},
            status='pending_approval' if flow.requires_approval else 'running',
        )
        if not flow.requires_approval:
            _execute_flow_nodes(run)
        runs.append(run)
    return runs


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

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        if not (is_admin_or_hr(request.user) or getattr(request.user, 'role', None) == 'manager'):
            return Response({'detail': 'Manager or admin required.'}, status=status.HTTP_403_FORBIDDEN)
        ref = self.get_object()
        if ref.status == 'paid':
            return Response({'detail': 'Already paid.'}, status=status.HTTP_400_BAD_REQUEST)
        ref.status = 'approved'
        ref.save(update_fields=['status'])
        return Response(ReferralRecordSerializer(ref).data)

    @action(detail=True, methods=['post'], url_path='mark-paid')
    def mark_paid(self, request, pk=None):
        if not (is_admin_or_hr(request.user) or getattr(request.user, 'role', None) == 'manager'):
            return Response({'detail': 'Manager or admin required.'}, status=status.HTTP_403_FORBIDDEN)
        ref = self.get_object()
        ref.status = 'paid'
        ref.paid_at = timezone.now()
        ref.save(update_fields=['status', 'paid_at'])
        return Response(ReferralRecordSerializer(ref).data)

    @action(detail=False, methods=['get'], url_path='export-csv')
    def export_csv(self, request):
        refs = self.get_queryset()
        resp = HttpResponse(content_type='text/csv')
        resp['Content-Disposition'] = 'attachment; filename="referrals-payouts.csv"'
        writer = csv.writer(resp)
        writer.writerow(['Deal', 'Commission', 'Status', 'Notes', 'Paid At'])
        total = Decimal('0.00')
        for r in refs:
            total += r.commission_amount
            writer.writerow([r.deal.title, str(r.commission_amount), r.status, r.notes, r.paid_at or ''])
        writer.writerow(['TOTAL', str(total), '', '', ''])
        return resp
