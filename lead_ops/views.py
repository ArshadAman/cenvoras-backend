import csv
from datetime import timedelta
import io
import uuid

from django.db import transaction
from django.utils.dateparse import parse_datetime

from django.db.models import Count, Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from hr.models import Employee
from lead_ops.models import (
    CampaignStageTemplate,
    DEFAULT_STAGE_NAMES,
    EmployeeGroup,
    GroupActivityLog,
    Lead,
    LeadCallLog,
    LeadImportBatch,
    LeadCampaign,
    LeadStageProgress,
)
from lead_ops.permissions import (
    LeadOpsPermission,
    get_active_tenant,
    get_employee_for_user,
    has_lead_ops_portal_access,
    is_admin_or_hr,
    is_group_coordinator,
    is_group_manager,
)
from lead_ops.serializers import (
    CampaignStageTemplateSerializer,
    EmployeeGroupSerializer,
    GroupActivityLogSerializer,
    LeadCampaignSerializer,
    LeadSerializer,
)
from lead_ops.services.activity_log import (
    log_group_activity,
    log_manager_override,
    was_touched_by_coordinator_or_employee,
)
from lead_ops.services.distribution_service import (
    auto_distribute_leads,
    get_eligible_active_employees,
    manual_distribute_leads,
)
from lead_ops.services.import_service import (
    commit_import,
    generate_import_template_bytes,
    preview_import,
)


def _accessible_groups_qs(user):
    tenant = get_active_tenant(user)
    qs = EmployeeGroup.objects.filter(tenant=tenant)
    if is_admin_or_hr(user):
        return qs
    emp = get_employee_for_user(user)
    q = Q(manager=user)
    if emp:
        q |= Q(coordinator=emp, is_active=True) | Q(members=emp, is_active=True)
    return qs.filter(q).distinct()


def _ensure_default_stages(campaign):
    if campaign.stage_templates.exists():
        return
    templates = [
        CampaignStageTemplate(
            tenant=campaign.tenant,
            campaign=campaign,
            group=campaign.group,
            name=name,
            order=idx,
            is_required=True,
        )
        for idx, name in enumerate(DEFAULT_STAGE_NAMES, start=1)
    ]
    CampaignStageTemplate.objects.bulk_create(templates)


class EmployeeGroupViewSet(viewsets.ModelViewSet):
    serializer_class = EmployeeGroupSerializer
    permission_classes = [permissions.IsAuthenticated, LeadOpsPermission]

    def get_queryset(self):
        return _accessible_groups_qs(self.request.user).select_related(
            'department', 'manager', 'coordinator'
        ).prefetch_related('members')

    def perform_create(self, serializer):
        user = self.request.user
        if not is_admin_or_hr(user) and getattr(user, 'role', None) != 'manager':
            raise PermissionDenied("Only Admin, HR, or Managers can create employee groups.")

        tenant = get_active_tenant(user)
        manager = serializer.validated_data.get('manager') or user
        if not is_admin_or_hr(user) and manager.id != user.id:
            raise PermissionDenied("Managers can only create groups assigned to themselves.")

        instance = serializer.save(tenant=tenant, manager=manager, created_by=user)
        if instance.coordinator and not instance.members.filter(id=instance.coordinator_id).exists():
            instance.members.add(instance.coordinator)

    def perform_update(self, serializer):
        user = self.request.user
        instance = serializer.instance
        if not is_group_manager(user, instance):
            raise PermissionDenied("Only the Group Manager or Admin/HR can update this group.")

        new_manager = serializer.validated_data.get('manager')
        if new_manager and new_manager.id != instance.manager_id and not is_admin_or_hr(user):
            raise PermissionDenied("Only Admin or HR can change the Group Manager.")

        updated = serializer.save()
        if updated.coordinator and not updated.members.filter(id=updated.coordinator_id).exists():
            updated.members.add(updated.coordinator)

    def perform_destroy(self, instance):
        if not is_group_manager(self.request.user, instance):
            raise PermissionDenied("Only the Group Manager or Admin/HR can delete this group.")
        instance.delete()

    @action(detail=True, methods=['post'], url_path='set-coordinator')
    def set_coordinator(self, request, pk=None):
        group = self.get_object()
        if not is_group_manager(request.user, group):
            return Response(
                {'error': 'Only the Group Manager or Admin/HR can assign or change the coordinator.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        employee_id = request.data.get('employee_id')
        previous_id = str(group.coordinator_id) if group.coordinator_id else None

        if not employee_id:
            group.coordinator = None
            group.save(update_fields=['coordinator', 'updated_at'])
            log_group_activity(
                group=group,
                actor=request.user,
                action='coordinator_assigned',
                details={'previous_coordinator_id': previous_id, 'new_coordinator_id': None},
            )
            return Response(self.get_serializer(group).data)

        emp = Employee.objects.filter(id=employee_id, tenant=group.tenant).first()
        if not emp:
            return Response({'error': 'Employee not found in this tenant.'}, status=status.HTTP_404_NOT_FOUND)
        if emp.status != 'active':
            return Response({'error': 'Coordinator must be an active employee.'}, status=status.HTTP_400_BAD_REQUEST)
        if not emp.user_id:
            return Response({'error': 'Coordinator must have a portal login (User account).'}, status=status.HTTP_400_BAD_REQUEST)

        group.coordinator = emp
        group.save(update_fields=['coordinator', 'updated_at'])
        group.members.add(emp)

        log_group_activity(
            group=group,
            actor=request.user,
            action='coordinator_assigned',
            details={'previous_coordinator_id': previous_id, 'new_coordinator_id': str(emp.id)},
        )
        return Response(self.get_serializer(group).data)


class LeadCampaignViewSet(viewsets.ModelViewSet):
    serializer_class = LeadCampaignSerializer
    permission_classes = [permissions.IsAuthenticated, LeadOpsPermission]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        accessible_groups = _accessible_groups_qs(self.request.user)
        qs = LeadCampaign.objects.filter(
            tenant=tenant,
            group__in=accessible_groups,
        ).select_related('group').prefetch_related('stage_templates')
        group_id = self.request.query_params.get('group')
        if group_id:
            qs = qs.filter(group_id=group_id)
        return qs

    def perform_create(self, serializer):
        user = self.request.user
        group = serializer.validated_data['group']
        if not (is_group_manager(user, group) or is_group_coordinator(user, group)):
            raise PermissionDenied("Only Admin, HR, Group Manager, or Coordinator can create campaigns.")
        tenant = get_active_tenant(user)
        campaign = serializer.save(tenant=tenant, created_by=user, updated_by=user)
        _ensure_default_stages(campaign)

    def perform_update(self, serializer):
        user = self.request.user
        instance = serializer.instance
        group = instance.group
        is_mgr = is_group_manager(user, group)
        if not (is_mgr or is_group_coordinator(user, group)):
            raise PermissionDenied("Only Admin, HR, Group Manager, or Coordinator can update campaigns.")
        if instance.locked_by_manager and not is_mgr:
            raise PermissionDenied("This campaign is locked by the Group Manager.")
        if 'locked_by_manager' in serializer.validated_data and not is_mgr:
            raise PermissionDenied("Only the Group Manager or Admin/HR can lock or unlock a campaign.")

        before = {
            'name': instance.name,
            'status': instance.status,
            'target_cold_calls': instance.target_cold_calls,
            'target_approvals': instance.target_approvals,
        }
        was_coord = is_mgr and was_touched_by_coordinator_or_employee(instance, group)
        updated = serializer.save(updated_by=user)
        if was_coord:
            after = {
                'name': updated.name,
                'status': updated.status,
                'target_cold_calls': updated.target_cold_calls,
                'target_approvals': updated.target_approvals,
            }
            log_manager_override(group, user, 'campaign_updated', before, after, campaign=updated)

    def perform_destroy(self, instance):
        user = self.request.user
        group = instance.group
        if not is_group_manager(user, group):
            raise PermissionDenied("Only the Group Manager or Admin/HR can delete campaigns.")
        if was_touched_by_coordinator_or_employee(instance, group):
            log_manager_override(
                group, user, 'campaign_deleted',
                before={'name': instance.name, 'status': instance.status},
                after={'deleted': True},
            )
        instance.delete()

    @action(detail=True, methods=['get'], url_path='import-template')
    def import_template(self, request, pk=None):
        self.get_object()
        content = generate_import_template_bytes()
        response = HttpResponse(
            content,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = 'attachment; filename="lead_import_template.xlsx"'
        return response

    @action(detail=True, methods=['post'], url_path='fetch-meta-leads')
    def fetch_meta_leads(self, request, pk=None):
        """Trigger a safe, deduplicated Meta Instant Form lead fetch into this Lead Ops campaign."""
        from crm.models import MetaAdConnection, MetaLeadFormMapping
        from crm.tasks_meta import backfill_meta_form_leads_task
        from hr.models import Employee

        campaign = self.get_object()
        if not (is_group_manager(request.user, campaign.group) or is_group_coordinator(request.user, campaign.group)):
            return Response({'error': 'Only Manager or Coordinator can fetch Meta leads.'}, status=status.HTTP_403_FORBIDDEN)

        tenant = get_active_tenant(request.user)
        connection_id = request.data.get('connection_id')
        form_id = str(request.data.get('form_id') or '').strip()
        try:
            days = max(1, min(int(request.data.get('days') or 30), 90))
        except (TypeError, ValueError):
            days = 30
        assignment_mode = request.data.get('assignment_mode') or 'round_robin'
        if assignment_mode not in ('round_robin', 'specific_rep', 'unassigned'):
            return Response({'error': 'Invalid assignment_mode.'}, status=status.HTTP_400_BAD_REQUEST)

        conn_qs = MetaAdConnection.objects.filter(tenant=tenant, status='active')
        conn = conn_qs.filter(id=connection_id).first() if connection_id else conn_qs.first()
        if not conn:
            return Response({'error': 'No active Meta Page connection found.'}, status=status.HTTP_404_NOT_FOUND)

        emp = None
        assign_emp_id = request.data.get('assign_to_employee_id')
        if assignment_mode == 'specific_rep' and assign_emp_id:
            emp = Employee.objects.filter(id=assign_emp_id, tenant=tenant).first()
            if not emp:
                return Response({'error': 'Selected employee was not found.'}, status=status.HTTP_400_BAD_REQUEST)

        conn.target_type = 'lead_campaign'
        conn.target_campaign = campaign
        conn.assign_to_group = campaign.group
        conn.assignment_mode = assignment_mode
        conn.assign_to_employee = emp
        conn.save(update_fields=['target_type', 'target_campaign', 'assign_to_group', 'assignment_mode', 'assign_to_employee', 'updated_at'])

        if form_id:
            MetaLeadFormMapping.objects.update_or_create(
                connection=conn,
                meta_form_id=form_id,
                defaults={
                    'tenant': tenant,
                    'target_type': 'lead_campaign',
                    'target_campaign': campaign,
                    'assign_to_group': campaign.group,
                    'assignment_mode': assignment_mode,
                    'assign_to_employee': emp,
                    'is_active': True,
                },
            )

        backfill_meta_form_leads_task.delay(str(conn.id), days=days, form_id=form_id)
        return Response(
            {
                'status': 'queued',
                'campaign_id': str(campaign.id),
                'connection_id': str(conn.id),
                'form_id': form_id or None,
                'days': days,
                'assignment_mode': assignment_mode,
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @action(detail=True, methods=['post'], url_path='import-preview')
    def import_preview(self, request, pk=None):
        campaign = self.get_object()
        if not (is_group_manager(request.user, campaign.group) or is_group_coordinator(request.user, campaign.group)):
            return Response({'error': 'Only Manager or Coordinator can import leads.'}, status=status.HTTP_403_FORBIDDEN)
        uploaded = request.FILES.get('file')
        if not uploaded:
            return Response({'error': 'Please upload a CSV or Excel file.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            data = preview_import(
                uploaded,
                campaign=campaign,
                mapping=request.data.get('mapping'),
                duplicate_policy=str(request.data.get('duplicate_policy') or 'skip').strip().lower(),
            )
        except Exception as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(data)

    @action(detail=True, methods=['post'], url_path='import-commit')
    def import_commit(self, request, pk=None):
        campaign = self.get_object()
        is_mgr = is_group_manager(request.user, campaign.group)
        if not (is_mgr or is_group_coordinator(request.user, campaign.group)):
            return Response({'error': 'Only Manager or Coordinator can import leads.'}, status=status.HTTP_403_FORBIDDEN)
        if campaign.locked_by_manager and not is_mgr:
            return Response({'error': 'Campaign is locked by Manager.'}, status=status.HTTP_403_FORBIDDEN)
        uploaded = request.FILES.get('file')
        if not uploaded:
            return Response({'error': 'Please upload a CSV or Excel file.'}, status=status.HTTP_400_BAD_REQUEST)
        mapping = request.data.get('mapping', {})
        duplicate_policy = str(request.data.get('duplicate_policy') or 'skip').strip().lower()
        try:
            result = commit_import(
                campaign,
                uploaded,
                mapping,
                request.user,
                duplicate_policy=duplicate_policy,
                file_name=getattr(uploaded, 'name', ''),
            )
        except Exception as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(result, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'], url_path='import-batches')
    def import_batches(self, request, pk=None):
        campaign = self.get_object()
        batches = LeadImportBatch.objects.filter(campaign=campaign).select_related('uploaded_by')[:25]
        return Response([
            {
                'id': str(b.id),
                'file_name': b.file_name,
                'duplicate_policy': b.duplicate_policy,
                'total_rows': b.total_rows,
                'created_count': b.created_count,
                'updated_count': b.updated_count,
                'skipped_duplicates': b.skipped_duplicates,
                'error_count': b.error_count,
                'status': b.status,
                'created_at': b.created_at,
                'rolled_back_at': b.rolled_back_at,
                'uploaded_by_name': (b.uploaded_by.get_full_name() or b.uploaded_by.username) if b.uploaded_by else '',
            }
            for b in batches
        ])

    @action(detail=True, methods=['get'], url_path=r'import-batches/(?P<batch_id>[^/.]+)/errors-csv')
    def import_batch_errors_csv(self, request, pk=None, batch_id=None):
        campaign = self.get_object()
        batch = LeadImportBatch.objects.filter(id=batch_id, campaign=campaign).first()
        if not batch:
            return Response({'error': 'Import batch not found.'}, status=status.HTTP_404_NOT_FOUND)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(['Row', 'Error', 'Raw Data'])
        for err in (batch.error_rows_json or []):
            writer.writerow([err.get('row', ''), err.get('error', ''), str(err.get('data', {}))])
        resp = HttpResponse(buf.getvalue(), content_type='text/csv')
        resp['Content-Disposition'] = f'attachment; filename="import_errors_{batch.id}.csv"'
        return resp

    @action(detail=True, methods=['post'], url_path=r'import-batches/(?P<batch_id>[^/.]+)/rollback')
    def import_batch_rollback(self, request, pk=None, batch_id=None):
        campaign = self.get_object()
        if not (is_group_manager(request.user, campaign.group) or is_group_coordinator(request.user, campaign.group)):
            return Response({'error': 'Only Manager or Coordinator can roll back imports.'}, status=status.HTTP_403_FORBIDDEN)
        batch = LeadImportBatch.objects.filter(id=batch_id, campaign=campaign).first()
        if not batch:
            return Response({'error': 'Import batch not found.'}, status=status.HTTP_404_NOT_FOUND)
        if batch.status == 'rolled_back':
            return Response({'error': 'This import batch has already been rolled back.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            eligible_qs = Lead.objects.filter(
                import_batch=batch,
                campaign=campaign,
                called_at__isnull=True,
                latest_call_outcome='',
                status__in=['new', 'cold_call_assigned'],
            )
            deleted_count, _ = eligible_qs.delete()
            preserved_count = Lead.objects.filter(import_batch=batch, campaign=campaign).count()
            batch.status = 'rolled_back'
            batch.rolled_back_at = timezone.now()
            batch.save(update_fields=['status', 'rolled_back_at'])
            log_group_activity(
                group=campaign.group,
                actor=request.user,
                action='leads_import_rolled_back',
                campaign=campaign,
                details={
                    'batch_id': str(batch.id),
                    'deleted_count': deleted_count,
                    'preserved_called_count': preserved_count,
                },
            )
        return Response({
            'batch_id': str(batch.id),
            'status': batch.status,
            'deleted_count': deleted_count,
            'preserved_called_count': preserved_count,
        })

    @action(detail=True, methods=['post'], url_path='toggle-lock')
    def toggle_lock(self, request, pk=None):
        campaign = self.get_object()
        if not is_group_manager(request.user, campaign.group):
            return Response(
                {'error': 'Only the Group Manager or Admin/HR can lock or unlock campaigns.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        campaign.locked_by_manager = not campaign.locked_by_manager
        campaign.updated_by = request.user
        campaign.save(update_fields=['locked_by_manager', 'updated_by', 'updated_at'])
        log_group_activity(
            group=campaign.group,
            actor=request.user,
            action='lock_toggled',
            campaign=campaign,
            details={'locked_by_manager': campaign.locked_by_manager},
        )
        return Response(self.get_serializer(campaign).data)

    @action(detail=True, methods=['get', 'post'], url_path='stage-templates')
    def stage_templates(self, request, pk=None):
        campaign = self.get_object()
        if request.method == 'GET':
            return Response(CampaignStageTemplateSerializer(campaign.stage_templates.all(), many=True).data)

        is_mgr = is_group_manager(request.user, campaign.group)
        if not (is_mgr or is_group_coordinator(request.user, campaign.group)):
            return Response({'error': 'Only Manager or Coordinator can configure stage templates.'}, status=status.HTTP_403_FORBIDDEN)
        if campaign.locked_by_manager and not is_mgr:
            return Response({'error': 'Campaign is locked by Manager.'}, status=status.HTTP_403_FORBIDDEN)

        stages_data = request.data.get('stages', [])
        if not isinstance(stages_data, list) or not stages_data:
            return Response({'error': 'Provide a non-empty list of stages.'}, status=status.HTTP_400_BAD_REQUEST)

        campaign.stage_templates.all().delete()
        created = []
        for idx, item in enumerate(stages_data, start=1):
            name = (item.get('name') or '').strip() if isinstance(item, dict) else str(item).strip()
            if not name:
                continue
            created.append(
                CampaignStageTemplate.objects.create(
                    tenant=campaign.tenant,
                    campaign=campaign,
                    group=campaign.group,
                    name=name,
                    order=item.get('order', idx) if isinstance(item, dict) else idx,
                    is_required=item.get('is_required', True) if isinstance(item, dict) else True,
                )
            )
        return Response(CampaignStageTemplateSerializer(created, many=True).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'], url_path='activity-logs')
    def activity_logs(self, request, pk=None):
        campaign = self.get_object()
        logs = GroupActivityLog.objects.filter(
            tenant=campaign.tenant,
            group=campaign.group,
        ).filter(Q(campaign=campaign) | Q(campaign__isnull=True)).select_related('actor')[:100]
        return Response(GroupActivityLogSerializer(logs, many=True).data)

    @action(detail=True, methods=['get'], url_path='caller-stats')
    def caller_stats(self, request, pk=None):
        campaign = self.get_object()
        eligible_members = get_eligible_active_employees(campaign.group)
        member_map = {str(emp.id): emp for emp in eligible_members}

        lead_rows = (
            Lead.objects.filter(campaign=campaign, assigned_caller__isnull=False)
            .values('assigned_caller_id', 'assigned_caller__full_name', 'assigned_caller__employee_code')
            .annotate(
                assigned_count=Count('id'),
                leads_called=Count('id', filter=Q(called_at__isnull=False) | ~Q(latest_call_outcome='')),
                remaining_not_called=Count('id', filter=Q(called_at__isnull=True, latest_call_outcome='')),
                qualified_or_pending=Count(
                    'id',
                    filter=Q(status__in=['pending_approval', 'approved', 'in_stages', 'completed']),
                ),
                callbacks_count=Count('id', filter=Q(latest_call_outcome='callback')),
            )
        )
        lead_stats_by_emp = {}
        for row in lead_rows:
            emp_id = str(row['assigned_caller_id'])
            lead_stats_by_emp[emp_id] = row
            if emp_id not in member_map:
                member_map[emp_id] = {
                    'id': emp_id,
                    'full_name': row['assigned_caller__full_name'] or 'Unknown',
                    'employee_code': row['assigned_caller__employee_code'] or '',
                }

        call_log_rows = (
            LeadCallLog.objects.filter(lead__campaign=campaign, caller__isnull=False)
            .values('caller_id', 'caller__full_name', 'caller__employee_code')
            .annotate(total_calls_logged=Count('id'))
        )
        calls_by_emp = {}
        for row in call_log_rows:
            emp_id = str(row['caller_id'])
            calls_by_emp[emp_id] = row['total_calls_logged']
            if emp_id not in member_map:
                member_map[emp_id] = {
                    'id': emp_id,
                    'full_name': row['caller__full_name'] or 'Unknown',
                    'employee_code': row['caller__employee_code'] or '',
                }

        callers = []
        for emp_id, member in member_map.items():
            full_name = member.full_name if hasattr(member, 'full_name') else member['full_name']
            emp_code = member.employee_code if hasattr(member, 'employee_code') else member['employee_code']
            stats = lead_stats_by_emp.get(emp_id, {})
            callers.append({
                'employee_id': emp_id,
                'full_name': full_name,
                'employee_code': emp_code,
                'assigned_count': stats.get('assigned_count', 0),
                'leads_called': stats.get('leads_called', 0),
                'total_calls_logged': calls_by_emp.get(emp_id, 0),
                'remaining_not_called': stats.get('remaining_not_called', 0),
                'qualified_or_pending': stats.get('qualified_or_pending', 0),
                'callbacks_count': stats.get('callbacks_count', 0),
            })

        unassigned_cold_call_count = Lead.objects.filter(
            campaign=campaign,
            assigned_caller__isnull=True,
            status__in=['new', 'cold_call_assigned', 'called'],
        ).count()
        unassigned_total_count = Lead.objects.filter(
            campaign=campaign,
            assigned_caller__isnull=True,
        ).count()

        current_emp = get_employee_for_user(request.user)
        can_distribute = is_group_manager(request.user, campaign.group) or is_group_coordinator(
            request.user, campaign.group
        )

        return Response({
            'campaign_id': str(campaign.id),
            'current_employee_id': str(current_emp.id) if current_emp else None,
            'can_distribute': can_distribute,
            'unassigned_count': unassigned_total_count,
            'unassigned_cold_call_count': unassigned_cold_call_count,
            'callers': callers,
        })

    @action(detail=True, methods=['post'], url_path='manual-distribute')
    def manual_distribute(self, request, pk=None):
        campaign = self.get_object()
        is_mgr = is_group_manager(request.user, campaign.group)
        if not (is_mgr or is_group_coordinator(request.user, campaign.group)):
            return Response(
                {'error': 'Only Manager or Coordinator can distribute leads manually.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        lead_ids = request.data.get('lead_ids') or []
        source = request.data.get('source', 'unassigned')
        raw_allocations = request.data.get('allocations')
        single_employee_id = request.data.get('employee_id')

        if not raw_allocations and single_employee_id:
            raw_allocations = [{'employee_id': single_employee_id, 'count': None}]
        if not raw_allocations or not isinstance(raw_allocations, list):
            return Response(
                {'error': 'Provide allocations or employee_id.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        tenant = get_active_tenant(request.user)
        allocations = []
        for item in raw_allocations:
            emp_id = item.get('employee_id')
            if not emp_id:
                continue
            emp = Employee.objects.filter(id=emp_id, tenant=tenant, status='active', user__isnull=False).first()
            if not emp:
                return Response(
                    {'error': 'Target employee must be active and have a portal login.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            count = item.get('count')
            if count is not None:
                try:
                    count = int(count)
                except (TypeError, ValueError):
                    return Response({'error': 'Allocation count must be an integer.'}, status=status.HTTP_400_BAD_REQUEST)
                if count <= 0:
                    continue
            allocations.append({'employee': emp, 'count': count})

        if not allocations:
            return Response(
                {'error': 'Specify at least one employee with a positive lead count.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        leads_qs = Lead.objects.filter(campaign=campaign).order_by('created_at', 'id')
        if lead_ids:
            leads_qs = leads_qs.filter(id__in=lead_ids)
            leads = list(leads_qs)
            if not is_mgr:
                locked = [lead.name for lead in leads if lead.locked_by_manager]
                if locked:
                    return Response(
                        {'error': f'Lead "{locked[0]}" is locked by the Group Manager.'},
                        status=status.HTTP_403_FORBIDDEN,
                    )
        else:
            if source == 'all_cold_call':
                leads_qs = leads_qs.filter(status__in=['new', 'cold_call_assigned', 'called'])
            else:
                leads_qs = leads_qs.filter(status__in=['new', 'cold_call_assigned'], assigned_caller__isnull=True)
            if not is_mgr:
                leads_qs = leads_qs.filter(locked_by_manager=False)
            leads = list(leads_qs)

        result = manual_distribute_leads(campaign, leads, allocations, request.user)
        return Response(result)


class LeadViewSet(viewsets.ModelViewSet):
    serializer_class = LeadSerializer
    permission_classes = [permissions.IsAuthenticated, LeadOpsPermission]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        accessible_groups = _accessible_groups_qs(self.request.user)
        qs = Lead.objects.filter(
            tenant=tenant,
            campaign__group__in=accessible_groups,
        ).select_related(
            'campaign', 'campaign__group', 'assigned_caller', 'assigned_closer', 'called_by'
        ).prefetch_related('call_logs', 'stages')

        campaign_ids = self.request.query_params.get('campaign_ids')
        if campaign_ids is not None:
            raw_campaign_ids = [value.strip() for value in campaign_ids.split(',') if value.strip()]
            try:
                parsed_campaign_ids = [uuid.UUID(value) for value in raw_campaign_ids]
            except (TypeError, ValueError, AttributeError):
                raise ValidationError({'campaign_ids': 'Provide comma-separated campaign IDs.'})
            qs = qs.filter(campaign_id__in=parsed_campaign_ids)
        else:
            campaign_id = self.request.query_params.get('campaign')
            if campaign_id:
                qs = qs.filter(campaign_id=campaign_id)

        metric = self.request.query_params.get('metric')
        metric_filters = {
            'called': Q(called_at__isnull=False),
            'approved': Q(status__in=['approved', 'in_stages', 'completed']),
            'closed': Q(status='completed'),
        }
        if metric and metric != 'total':
            if metric not in metric_filters:
                raise ValidationError({'metric': 'Choose total, called, approved, or closed.'})
            qs = qs.filter(metric_filters[metric])

        lead_status = self.request.query_params.get('status')
        if lead_status:
            statuses = [s.strip() for s in lead_status.split(',') if s.strip()]
            if len(statuses) == 1:
                qs = qs.filter(status=statuses[0])
            elif statuses:
                qs = qs.filter(status__in=statuses)
        outcome = self.request.query_params.get('outcome')
        if outcome:
            qs = qs.filter(latest_call_outcome=outcome)
        source_filter = (self.request.query_params.get('source') or '').strip()
        if source_filter:
            qs = qs.filter(source=source_filter)
        search = (self.request.query_params.get('search') or '').strip()
        if search:
            qs = qs.filter(
                Q(name__icontains=search)
                | Q(phone__icontains=search)
                | Q(email__icontains=search)
                | Q(company__icontains=search)
            )
        caller_id = self.request.query_params.get('assigned_caller')
        if caller_id == 'unassigned':
            qs = qs.filter(assigned_caller__isnull=True)
        elif caller_id:
            qs = qs.filter(assigned_caller_id=caller_id)
        closer_id = self.request.query_params.get('assigned_closer')
        if closer_id:
            qs = qs.filter(assigned_closer_id=closer_id)
        return qs

    def perform_create(self, serializer):
        user = self.request.user
        campaign = serializer.validated_data['campaign']
        group = campaign.group
        if not (is_group_manager(user, group) or is_group_coordinator(user, group)):
            raise PermissionDenied("Only Admin, HR, Manager, or Coordinator can create leads.")
        serializer.save(tenant=campaign.tenant, created_by=user, updated_by=user)

    def perform_update(self, serializer):
        user = self.request.user
        instance = serializer.instance
        group = instance.campaign.group
        is_mgr = is_group_manager(user, group)
        if not (is_mgr or is_group_coordinator(user, group)):
            raise PermissionDenied("Only Admin, HR, Manager, or Coordinator can edit lead details.")
        if instance.locked_by_manager and not is_mgr:
            raise PermissionDenied("This lead is locked by the Group Manager.")
        if 'locked_by_manager' in serializer.validated_data and not is_mgr:
            raise PermissionDenied("Only the Group Manager or Admin/HR can lock or unlock a lead.")

        before = {
            'name': instance.name,
            'status': instance.status,
            'assigned_caller_id': str(instance.assigned_caller_id) if instance.assigned_caller_id else None,
            'assigned_closer_id': str(instance.assigned_closer_id) if instance.assigned_closer_id else None,
        }
        was_coord = is_mgr and was_touched_by_coordinator_or_employee(instance, group)
        updated = serializer.save(updated_by=user)
        if was_coord:
            after = {
                'name': updated.name,
                'status': updated.status,
                'assigned_caller_id': str(updated.assigned_caller_id) if updated.assigned_caller_id else None,
                'assigned_closer_id': str(updated.assigned_closer_id) if updated.assigned_closer_id else None,
            }
            log_manager_override(group, user, 'lead_updated', before, after, campaign=updated.campaign, lead=updated)

    def perform_destroy(self, instance):
        user = self.request.user
        group = instance.campaign.group
        if not is_group_manager(user, group):
            raise PermissionDenied("Only the Group Manager or Admin/HR can delete leads.")
        if was_touched_by_coordinator_or_employee(instance, group):
            log_manager_override(
                group, user, 'lead_deleted',
                before={'name': instance.name, 'status': instance.status},
                after={'deleted': True},
                campaign=instance.campaign,
            )
        instance.delete()

    @action(detail=False, methods=['post'], url_path='bulk-assign')
    def bulk_assign(self, request):
        lead_ids = request.data.get('lead_ids', [])
        employee_id = request.data.get('employee_id')
        unassign = bool(request.data.get('unassign')) or employee_id == 'unassigned' or employee_id is None or employee_id == ''
        assign_role = request.data.get('role', 'caller')
        if not lead_ids or (not unassign and not employee_id):
            return Response({'error': 'lead_ids and employee_id are required.'}, status=status.HTTP_400_BAD_REQUEST)

        leads = list(self.get_queryset().filter(id__in=lead_ids))
        if not leads:
            return Response({'error': 'No matching leads found.'}, status=status.HTTP_404_NOT_FOUND)

        emp = None
        if not unassign:
            tenant = get_active_tenant(request.user)
            emp = Employee.objects.filter(id=employee_id, tenant=tenant, status='active', user__isnull=False).first()
            if not emp:
                return Response({'error': 'Target employee must be active and have a portal login.'}, status=status.HTTP_400_BAD_REQUEST)

        target_field = 'assigned_closer' if assign_role == 'closer' else 'assigned_caller'
        for lead in leads:
            group = lead.campaign.group
            is_mgr = is_group_manager(request.user, group)
            if not (is_mgr or is_group_coordinator(request.user, group)):
                return Response({'error': 'Only Manager or Coordinator can assign leads.'}, status=status.HTTP_403_FORBIDDEN)
            if lead.locked_by_manager and not is_mgr:
                return Response({'error': f'Lead "{lead.name}" is locked by the Group Manager.'}, status=status.HTTP_403_FORBIDDEN)
            if group.coordinator_id != emp.id and not group.members.filter(id=emp.id).exists():
                return Response({'error': 'Target employee must belong to the campaign group.'}, status=status.HTTP_400_BAD_REQUEST)

        for lead in leads:
            setattr(lead, target_field, emp)
            if target_field == 'assigned_caller':
                if unassign and lead.status == 'cold_call_assigned' and not lead.called_at:
                    lead.status = 'new'
                elif not unassign and lead.status == 'new':
                    lead.status = 'cold_call_assigned'
            lead.updated_by = request.user
            lead.save(update_fields=[target_field, 'status', 'updated_by', 'updated_at'])

        first_campaign = leads[0].campaign
        log_group_activity(
            group=first_campaign.group,
            actor=request.user,
            action='lead_assigned',
            campaign=first_campaign,
            details={
                'mode': 'unassign' if unassign else 'bulk_assign',
                'target_field': target_field,
                'employee_id': str(emp.id) if emp else None,
                'count': len(leads),
            },
        )
        return Response({'assigned_count': len(leads), 'employee_id': str(emp.id) if emp else None})

    @action(detail=False, methods=['post'], url_path='auto-distribute')
    def auto_distribute(self, request):
        campaign_id = request.data.get('campaign_id')
        lead_ids = request.data.get('lead_ids')
        employee_ids = request.data.get('employee_ids')
        assign_role = request.data.get('role', 'caller')

        if not campaign_id:
            return Response({'error': 'campaign_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        tenant = get_active_tenant(request.user)
        accessible_groups = _accessible_groups_qs(request.user)
        campaign = LeadCampaign.objects.filter(id=campaign_id, tenant=tenant, group__in=accessible_groups).first()
        if not campaign:
            return Response({'error': 'Campaign not found.'}, status=status.HTTP_404_NOT_FOUND)

        is_mgr = is_group_manager(request.user, campaign.group)
        if not (is_mgr or is_group_coordinator(request.user, campaign.group)):
            return Response({'error': 'Only Manager or Coordinator can auto-distribute leads.'}, status=status.HTTP_403_FORBIDDEN)

        leads_qs = Lead.objects.filter(campaign=campaign)
        if lead_ids:
            leads_qs = leads_qs.filter(id__in=lead_ids)
        else:
            leads_qs = leads_qs.filter(status='new', assigned_caller__isnull=True)

        if not is_mgr:
            leads_qs = leads_qs.filter(locked_by_manager=False)

        leads = list(leads_qs.order_by('created_at', 'id'))
        employees = get_eligible_active_employees(campaign.group, employee_ids=employee_ids)
        target_field = 'assigned_closer' if assign_role == 'closer' else 'assigned_caller'

        try:
            result = auto_distribute_leads(campaign, leads, employees, request.user, target_field=target_field)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(result)

    @action(detail=True, methods=['post'], url_path='log-call')
    def log_call(self, request, pk=None):
        lead = self.get_object()
        outcome = (request.data.get('outcome') or '').strip()
        notes = (request.data.get('notes') or '').strip()
        valid_outcomes = {choice[0] for choice in Lead.OUTCOME_CHOICES}
        if outcome not in valid_outcomes:
            return Response({'error': f'Invalid outcome. Choose from: {sorted(valid_outcomes)}'}, status=status.HTTP_400_BAD_REQUEST)

        caller_emp = get_employee_for_user(request.user)
        call_log = LeadCallLog.objects.create(
            tenant=lead.tenant,
            lead=lead,
            caller=caller_emp,
            outcome=outcome,
            notes=notes,
        )
        lead.latest_call_outcome = outcome
        lead.call_notes = notes
        lead.called_at = timezone.now()
        lead.called_by = caller_emp
        if lead.status in ('new', 'cold_call_assigned'):
            lead.status = 'called'
        lead.updated_by = request.user
        lead.save(update_fields=[
            'latest_call_outcome', 'call_notes', 'called_at', 'called_by',
            'status', 'updated_by', 'updated_at',
        ])

        log_group_activity(
            group=lead.campaign.group,
            actor=request.user,
            action='call_logged',
            campaign=lead.campaign,
            lead=lead,
            details={'outcome': outcome, 'call_log_id': str(call_log.id)},
        )

        if outcome == 'callback':
            from crm.models import ActivityLog as CrmActivityLog, Task as CrmTask
            raw_cb = request.data.get('callback_at')
            due_at = parse_datetime(str(raw_cb)) if raw_cb else None
            if due_at is not None and timezone.is_naive(due_at):
                due_at = timezone.make_aware(due_at, timezone.get_current_timezone())
            if due_at is None:
                due_at = timezone.now() + timedelta(hours=24)

            cb_task = CrmTask.objects.create(
                tenant=lead.tenant,
                title=f"Callback: {lead.name or lead.phone}"[:200],
                description=notes or f"Scheduled callback from campaign {lead.campaign.name}",
                task_type='callback',
                due_at=due_at,
                priority='high',
                status='pending',
                assigned_to=request.user,
                assigned_employee=caller_emp or lead.assigned_caller,
                lead=lead,
                source_call_log=call_log,
            )
            CrmActivityLog.objects.create(
                tenant=lead.tenant,
                actor=request.user,
                activity_type='task',
                subject=f"Auto-scheduled callback task for {lead.name or lead.phone}",
                body=notes,
                lead=lead,
                metadata={
                    'call_log_id': str(call_log.id),
                    'task_id': str(cb_task.id),
                    'outcome': 'callback',
                },
            )
        lead = Lead.objects.select_related(
            'campaign', 'campaign__group', 'assigned_caller', 'assigned_closer', 'called_by'
        ).prefetch_related('call_logs', 'stages').get(pk=lead.pk)
        return Response(self.get_serializer(lead).data)

    @action(detail=True, methods=['post'], url_path='submit-approval')
    def submit_approval(self, request, pk=None):
        lead = self.get_object()
        lead.status = 'pending_approval'
        lead.updated_by = request.user
        lead.save(update_fields=['status', 'updated_by', 'updated_at'])
        return Response(self.get_serializer(lead).data)

    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        lead = self.get_object()
        group = lead.campaign.group
        is_mgr = is_group_manager(request.user, group)
        if not (is_mgr or is_group_coordinator(request.user, group)):
            return Response({'error': 'Only Manager or Coordinator can approve leads.'}, status=status.HTTP_403_FORBIDDEN)
        if lead.locked_by_manager and not is_mgr:
            return Response({'error': 'This lead is locked by the Group Manager.'}, status=status.HTTP_403_FORBIDDEN)

        approvals_done = lead.campaign.leads.filter(status__in=['approved', 'in_stages', 'completed']).count()
        soft_cap_reached = approvals_done >= lead.campaign.target_approvals
        if soft_cap_reached and not is_mgr:
            return Response(
                {
                    'error': 'Approval target cap reached. Only the Group Manager or Admin can approve beyond target.',
                    'soft_cap_reached': True,
                    'approvals_done': approvals_done,
                    'target_approvals': lead.campaign.target_approvals,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        closer_id = request.data.get('closer_id')
        closer = lead.assigned_closer or lead.assigned_caller
        if closer_id:
            closer = Employee.objects.filter(
                id=closer_id, tenant=lead.tenant, status='active', user__isnull=False
            ).first()
            if not closer:
                return Response({'error': 'Closer must be an active employee with a portal login.'}, status=status.HTTP_400_BAD_REQUEST)
            if group.coordinator_id != closer.id and not group.members.filter(id=closer.id).exists():
                return Response({'error': 'Closer must belong to the campaign group.'}, status=status.HTTP_400_BAD_REQUEST)

        _ensure_default_stages(lead.campaign)
        has_stages = LeadStageProgress.objects.filter(lead=lead).exists()
        if not has_stages:
            stage_rows = [
                LeadStageProgress(
                    tenant=lead.tenant,
                    lead=lead,
                    stage_template=tmpl,
                    stage_name=tmpl.name,
                    order=tmpl.order,
                    status='pending',
                )
                for tmpl in lead.campaign.stage_templates.all()
            ]
            if stage_rows:
                LeadStageProgress.objects.bulk_create(stage_rows)
                has_stages = True

        lead.assigned_closer = closer
        lead.approved_by = request.user
        lead.approved_at = timezone.now()
        lead.status = 'in_stages' if has_stages else 'approved'
        lead.updated_by = request.user
        lead.save(update_fields=[
            'assigned_closer', 'approved_by', 'approved_at', 'status', 'updated_by', 'updated_at',
        ])
        lead = Lead.objects.select_related(
            'campaign', 'campaign__group', 'assigned_caller', 'assigned_closer', 'called_by'
        ).prefetch_related('call_logs', 'stages').get(pk=lead.pk)

        log_group_activity(
            group=group,
            actor=request.user,
            action='lead_approved',
            campaign=lead.campaign,
            lead=lead,
            details={'soft_cap_warning': soft_cap_reached, 'closer_id': str(closer.id) if closer else None},
        )
        if soft_cap_reached and is_mgr:
            log_manager_override(
                group=group,
                actor=request.user,
                override_action='approve_beyond_cap',
                before={'approvals_done': approvals_done, 'target': lead.campaign.target_approvals},
                after={'approvals_done': approvals_done + 1},
                campaign=lead.campaign,
                lead=lead,
            )

        data = self.get_serializer(lead).data
        data['soft_cap_warning'] = soft_cap_reached
        return Response(data)

    @action(detail=True, methods=['post'], url_path='reject')
    def reject(self, request, pk=None):
        lead = self.get_object()
        group = lead.campaign.group
        is_mgr = is_group_manager(request.user, group)
        if not (is_mgr or is_group_coordinator(request.user, group)):
            return Response({'error': 'Only Manager or Coordinator can reject leads.'}, status=status.HTTP_403_FORBIDDEN)
        if lead.locked_by_manager and not is_mgr:
            return Response({'error': 'This lead is locked by the Group Manager.'}, status=status.HTTP_403_FORBIDDEN)

        before_status = lead.status
        lead.status = 'rejected'
        lead.updated_by = request.user
        lead.save(update_fields=['status', 'updated_by', 'updated_at'])
        if is_mgr and was_touched_by_coordinator_or_employee(lead, group):
            log_manager_override(
                group, request.user, 'lead_rejected',
                before={'status': before_status},
                after={'status': 'rejected'},
                campaign=lead.campaign,
                lead=lead,
            )
        return Response(self.get_serializer(lead).data)

    @action(detail=True, methods=['post'], url_path='reassign-closer')
    def reassign_closer(self, request, pk=None):
        lead = self.get_object()
        group = lead.campaign.group
        is_mgr = is_group_manager(request.user, group)
        if not (is_mgr or is_group_coordinator(request.user, group)):
            return Response({'error': 'Only Manager or Coordinator can reassign closer.'}, status=status.HTTP_403_FORBIDDEN)
        if lead.locked_by_manager and not is_mgr:
            return Response({'error': 'This lead is locked by the Group Manager.'}, status=status.HTTP_403_FORBIDDEN)

        employee_id = request.data.get('employee_id')
        emp = Employee.objects.filter(id=employee_id, tenant=lead.tenant, status='active', user__isnull=False).first()
        if not emp:
            return Response({'error': 'Closer must be an active employee with a portal login.'}, status=status.HTTP_400_BAD_REQUEST)
        if group.coordinator_id != emp.id and not group.members.filter(id=emp.id).exists():
            return Response({'error': 'Closer must belong to the campaign group.'}, status=status.HTTP_400_BAD_REQUEST)

        before_closer = str(lead.assigned_closer_id) if lead.assigned_closer_id else None
        lead.assigned_closer = emp
        lead.updated_by = request.user
        lead.save(update_fields=['assigned_closer', 'updated_by', 'updated_at'])
        log_group_activity(
            group=group,
            actor=request.user,
            action='lead_assigned',
            campaign=lead.campaign,
            lead=lead,
            details={'mode': 'reassign_closer', 'before': before_closer, 'after': str(emp.id)},
        )
        return Response(self.get_serializer(lead).data)

    @action(detail=True, methods=['post'], url_path='update-stage')
    def update_stage(self, request, pk=None):
        lead = self.get_object()
        group = lead.campaign.group
        is_mgr = is_group_manager(request.user, group)
        stage_id = request.data.get('stage_id')
        new_status = (request.data.get('status') or '').strip()
        notes = request.data.get('notes')

        stage = lead.stages.filter(id=stage_id).first()
        if not stage:
            return Response({'error': 'Stage not found for this lead.'}, status=status.HTTP_404_NOT_FOUND)

        if (lead.locked_by_manager or stage.locked_by_manager) and not is_mgr:
            return Response({'error': 'This stage is locked by the Group Manager.'}, status=status.HTTP_403_FORBIDDEN)

        valid_statuses = {choice[0] for choice in LeadStageProgress.STATUS_CHOICES}
        if new_status not in valid_statuses:
            return Response({'error': f'Invalid stage status. Choose from: {sorted(valid_statuses)}'}, status=status.HTTP_400_BAD_REQUEST)

        stage.status = new_status
        if notes is not None:
            stage.notes = notes
        if new_status == 'completed':
            stage.completed_by = get_employee_for_user(request.user)
            stage.completed_at = timezone.now()
        stage.save()

        required_stages = lead.stages.filter(
            Q(stage_template__isnull=True) | Q(stage_template__is_required=True)
        )
        if required_stages.exists() and not required_stages.exclude(status__in=['completed', 'skipped']).exists():
            lead.status = 'completed'
        elif lead.status == 'approved':
            lead.status = 'in_stages'
        lead.updated_by = request.user
        lead.save(update_fields=['status', 'updated_by', 'updated_at'])

        log_group_activity(
            group=group,
            actor=request.user,
            action='stage_updated',
            campaign=lead.campaign,
            lead=lead,
            details={'stage_id': str(stage.id), 'stage_name': stage.stage_name, 'status': new_status},
        )
        lead = Lead.objects.select_related(
            'campaign', 'campaign__group', 'assigned_caller', 'assigned_closer', 'called_by'
        ).prefetch_related('call_logs', 'stages').get(pk=lead.pk)
        return Response(self.get_serializer(lead).data)

    @action(detail=True, methods=['post'], url_path='toggle-lock')
    def toggle_lock(self, request, pk=None):
        lead = self.get_object()
        group = lead.campaign.group
        if not is_group_manager(request.user, group):
            return Response(
                {'error': 'Only the Group Manager or Admin/HR can lock or unlock items.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        stage_id = request.data.get('stage_id')
        if stage_id:
            stage = lead.stages.filter(id=stage_id).first()
            if not stage:
                return Response({'error': 'Stage not found.'}, status=status.HTTP_404_NOT_FOUND)
            stage.locked_by_manager = not stage.locked_by_manager
            stage.save(update_fields=['locked_by_manager', 'updated_at'])
            log_group_activity(
                group=group,
                actor=request.user,
                action='lock_toggled',
                campaign=lead.campaign,
                lead=lead,
                details={'stage_id': str(stage.id), 'locked_by_manager': stage.locked_by_manager},
            )
            return Response(self.get_serializer(lead).data)

        lead.locked_by_manager = not lead.locked_by_manager
        lead.updated_by = request.user
        lead.save(update_fields=['locked_by_manager', 'updated_by', 'updated_at'])
        log_group_activity(
            group=group,
            actor=request.user,
            action='lock_toggled',
            campaign=lead.campaign,
            lead=lead,
            details={'locked_by_manager': lead.locked_by_manager},
        )
        return Response(self.get_serializer(lead).data)


class MyLeadOpsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        tenant = get_active_tenant(user)
        has_access = has_lead_ops_portal_access(user)
        if not has_access:
            return Response({
                'has_access': False,
                'is_coordinator': False,
                'coordinated_groups': [],
                'groups': [],
                'assigned_calls': [],
                'assigned_stages': [],
                'personal_progress': {
                    'calls_completed': 0,
                    'qualified_leads': 0,
                    'stages_completed': 0,
                    'total_assigned_calls': 0,
                    'total_assigned_stages': 0,
                },
            })

        emp = get_employee_for_user(user)
        groups_qs = _accessible_groups_qs(user).filter(is_active=True).select_related('department')
        coordinated_groups = []
        groups_data = []
        for grp in groups_qs:
            is_coord = bool(emp and grp.coordinator_id == emp.id)
            item = {
                'id': str(grp.id),
                'name': grp.name,
                'department_id': str(grp.department_id),
                'department_name': grp.department.name,
                'is_coordinator': is_coord,
            }
            groups_data.append(item)
            if is_coord:
                coordinated_groups.append(item)

        if emp:
            assigned_calls_qs = Lead.objects.filter(
                tenant=tenant,
                assigned_caller=emp,
                status__in=['new', 'cold_call_assigned', 'called'],
            ).select_related('campaign', 'campaign__group').prefetch_related('call_logs', 'stages')
            assigned_stages_qs = Lead.objects.filter(
                tenant=tenant,
                assigned_closer=emp,
                status__in=['approved', 'in_stages'],
            ).select_related('campaign', 'campaign__group').prefetch_related('call_logs', 'stages')

            calls_completed = Lead.objects.filter(tenant=tenant, called_by=emp).count()
            qualified_leads = Lead.objects.filter(
                tenant=tenant,
                called_by=emp,
                status__in=['pending_approval', 'approved', 'in_stages', 'completed'],
            ).count()
            stages_completed = LeadStageProgress.objects.filter(
                tenant=tenant,
                completed_by=emp,
                status='completed',
            ).count()
        else:
            assigned_calls_qs = Lead.objects.none()
            assigned_stages_qs = Lead.objects.none()
            calls_completed = 0
            qualified_leads = 0
            stages_completed = 0

        return Response({
            'has_access': True,
            'is_coordinator': len(coordinated_groups) > 0,
            'coordinated_groups': coordinated_groups,
            'groups': groups_data,
            'assigned_calls': LeadSerializer(assigned_calls_qs, many=True).data,
            'assigned_stages': LeadSerializer(assigned_stages_qs, many=True).data,
            'personal_progress': {
                'calls_completed': calls_completed,
                'qualified_leads': qualified_leads,
                'stages_completed': stages_completed,
                'total_assigned_calls': assigned_calls_qs.count(),
                'total_assigned_stages': assigned_stages_qs.count(),
            },
        })
