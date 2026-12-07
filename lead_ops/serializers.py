from django.contrib.auth import get_user_model
from rest_framework import serializers

from cenvoras.serializer_fields import TenantScopedPrimaryKeyRelatedField
from hr.models import Department, Employee
from lead_ops.models import (
    CampaignStageTemplate,
    EmployeeGroup,
    GroupActivityLog,
    Lead,
    LeadCallLog,
    LeadCampaign,
    LeadStageProgress,
)
from lead_ops.permissions import get_active_tenant


User = get_user_model()


class EmployeeMiniSerializer(serializers.ModelSerializer):
    class Meta:
        model = Employee
        fields = ['id', 'employee_code', 'full_name', 'personal_email', 'status', 'user_id']


class EmployeeGroupSerializer(serializers.ModelSerializer):
    department_name = serializers.CharField(source='department.name', read_only=True)
    manager_name = serializers.SerializerMethodField()
    coordinator_name = serializers.CharField(source='coordinator.full_name', read_only=True, default=None)
    members_detail = EmployeeMiniSerializer(source='members', many=True, read_only=True)
    member_ids = TenantScopedPrimaryKeyRelatedField(
        many=True,
        queryset=Employee.objects.all(),
        source='members',
        tenant_field='tenant',
        required=False,
        write_only=True,
    )
    department = TenantScopedPrimaryKeyRelatedField(
        queryset=Department.objects.all(),
        tenant_field='tenant',
    )
    coordinator = TenantScopedPrimaryKeyRelatedField(
        queryset=Employee.objects.all(),
        tenant_field='tenant',
        required=False,
        allow_null=True,
    )
    manager = TenantScopedPrimaryKeyRelatedField(
        queryset=User.objects.all(),
        tenant_field='__user_tenant__',
        required=False,
    )

    class Meta:
        model = EmployeeGroup
        fields = [
            'id', 'tenant', 'department', 'department_name', 'name', 'description',
            'is_active', 'manager', 'manager_name', 'coordinator', 'coordinator_name',
            'member_ids', 'members_detail', 'created_by', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'tenant', 'created_by', 'created_at', 'updated_at']

    def get_manager_name(self, obj):
        if not obj.manager:
            return None
        full = f"{obj.manager.first_name} {obj.manager.last_name}".strip()
        return full or obj.manager.username

    def _get_tenant(self):
        request = self.context.get('request')
        if request and getattr(request, 'user', None):
            return get_active_tenant(request.user)
        return None

    def validate_department(self, value):
        tenant = self._get_tenant()
        if tenant and value.tenant_id != tenant.id:
            raise serializers.ValidationError("Department does not belong to your tenant.")
        return value

    def validate_manager(self, value):
        tenant = self._get_tenant()
        if tenant and get_active_tenant(value).id != tenant.id:
            raise serializers.ValidationError("Manager must belong to your tenant.")
        return value

    def validate_coordinator(self, value):
        if value is None:
            return value
        tenant = self._get_tenant()
        if tenant and value.tenant_id != tenant.id:
            raise serializers.ValidationError("Coordinator must belong to your tenant.")
        if value.status != 'active':
            raise serializers.ValidationError("Coordinator must be an active employee.")
        if not value.user_id:
            raise serializers.ValidationError("Coordinator must have a portal login (User account).")
        return value

    def validate_member_ids(self, value):
        for emp in value:
            if emp.status != 'active':
                raise serializers.ValidationError(f"Employee {emp.full_name} is not active.")
            if not emp.user_id:
                raise serializers.ValidationError(f"Employee {emp.full_name} does not have a portal login.")
        return value

    def validate_name(self, value):
        tenant = self._get_tenant()
        if tenant:
            qs = EmployeeGroup.objects.filter(tenant=tenant, name__iexact=value)
            if self.instance:
                qs = qs.exclude(id=self.instance.id)
            if qs.exists():
                raise serializers.ValidationError("An employee group with this name already exists.")
        return value


class CampaignStageTemplateSerializer(serializers.ModelSerializer):
    class Meta:
        model = CampaignStageTemplate
        fields = ['id', 'campaign', 'group', 'name', 'order', 'is_required', 'created_at']
        read_only_fields = ['id', 'created_at']


class LeadCampaignSerializer(serializers.ModelSerializer):
    group = TenantScopedPrimaryKeyRelatedField(
        queryset=EmployeeGroup.objects.all(),
        tenant_field='tenant',
    )
    group_name = serializers.CharField(source='group.name', read_only=True)
    calls_done = serializers.SerializerMethodField()
    total_call_attempts = serializers.SerializerMethodField()
    approvals_done = serializers.SerializerMethodField()
    completed_leads_count = serializers.SerializerMethodField()
    total_leads = serializers.SerializerMethodField()
    stage_templates = CampaignStageTemplateSerializer(many=True, read_only=True)

    class Meta:
        model = LeadCampaign
        fields = [
            'id', 'tenant', 'group', 'group_name', 'name', 'description', 'status',
            'target_cold_calls', 'target_approvals', 'start_date', 'end_date',
            'created_by', 'updated_by', 'locked_by_manager',
            'calls_done', 'total_call_attempts', 'approvals_done', 'completed_leads_count', 'total_leads',
            'stage_templates', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'tenant', 'created_by', 'updated_by', 'created_at', 'updated_at']

    def validate_group(self, value):
        request = self.context.get('request')
        if request and getattr(request, 'user', None):
            tenant = get_active_tenant(request.user)
            if value.tenant_id != tenant.id:
                raise serializers.ValidationError("Group does not belong to your tenant.")
        return value

    def get_calls_done(self, obj):
        return obj.leads.filter(called_at__isnull=False).count()

    def get_total_call_attempts(self, obj):
        return LeadCallLog.objects.filter(lead__campaign=obj).count()

    def get_approvals_done(self, obj):
        return obj.leads.filter(status__in=['approved', 'in_stages', 'completed']).count()

    def get_completed_leads_count(self, obj):
        return obj.leads.filter(status='completed').count()

    def get_total_leads(self, obj):
        return obj.leads.count()


class LeadCallLogSerializer(serializers.ModelSerializer):
    caller_name = serializers.CharField(source='caller.full_name', read_only=True, default=None)

    class Meta:
        model = LeadCallLog
        fields = ['id', 'lead', 'caller', 'caller_name', 'outcome', 'notes', 'called_at']
        read_only_fields = ['id', 'called_at']


class LeadStageProgressSerializer(serializers.ModelSerializer):
    completed_by_name = serializers.CharField(source='completed_by.full_name', read_only=True, default=None)

    class Meta:
        model = LeadStageProgress
        fields = [
            'id', 'lead', 'stage_template', 'stage_name', 'order', 'status',
            'notes', 'completed_by', 'completed_by_name', 'completed_at',
            'locked_by_manager', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'completed_by', 'completed_at', 'created_at', 'updated_at']


class LeadSerializer(serializers.ModelSerializer):
    campaign = TenantScopedPrimaryKeyRelatedField(
        queryset=LeadCampaign.objects.all(),
        tenant_field='tenant',
    )
    assigned_caller = TenantScopedPrimaryKeyRelatedField(
        queryset=Employee.objects.all(),
        tenant_field='tenant',
        required=False,
        allow_null=True,
    )
    assigned_closer = TenantScopedPrimaryKeyRelatedField(
        queryset=Employee.objects.all(),
        tenant_field='tenant',
        required=False,
        allow_null=True,
    )
    assigned_caller_name = serializers.CharField(source='assigned_caller.full_name', read_only=True, default=None)
    assigned_closer_name = serializers.CharField(source='assigned_closer.full_name', read_only=True, default=None)
    called_by_name = serializers.CharField(source='called_by.full_name', read_only=True, default=None)
    call_count = serializers.SerializerMethodField()
    call_logs = LeadCallLogSerializer(many=True, read_only=True)
    stages = LeadStageProgressSerializer(many=True, read_only=True)

    class Meta:
        model = Lead
        fields = [
            'id', 'tenant', 'campaign', 'name', 'phone', 'email', 'company', 'source',
            'metadata', 'status', 'latest_call_outcome', 'call_notes', 'called_at',
            'called_by', 'called_by_name', 'call_count', 'assigned_caller', 'assigned_caller_name',
            'assigned_closer', 'assigned_closer_name', 'approved_by', 'approved_at',
            'created_by', 'updated_by', 'locked_by_manager',
            'call_logs', 'stages', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'tenant', 'status', 'called_at', 'called_by', 'approved_by', 'approved_at',
            'created_by', 'updated_by', 'created_at', 'updated_at',
        ]

    def get_call_count(self, obj):
        return len(obj.call_logs.all())

    def validate_campaign(self, value):
        request = self.context.get('request')
        if request and getattr(request, 'user', None):
            tenant = get_active_tenant(request.user)
            if value.tenant_id != tenant.id:
                raise serializers.ValidationError("Campaign does not belong to your tenant.")
        return value


class GroupActivityLogSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = GroupActivityLog
        fields = [
            'id', 'group', 'campaign', 'lead', 'actor', 'actor_name',
            'actor_role', 'action', 'details', 'created_at',
        ]
        read_only_fields = fields

    def get_actor_name(self, obj):
        if not obj.actor:
            return None
        full = f"{obj.actor.first_name} {obj.actor.last_name}".strip()
        return full or obj.actor.username
