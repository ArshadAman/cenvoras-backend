from django.contrib import admin

from .models import (
    CampaignStageTemplate,
    EmployeeGroup,
    GroupActivityLog,
    Lead,
    LeadCallLog,
    LeadCampaign,
    LeadStageProgress,
)


@admin.register(EmployeeGroup)
class EmployeeGroupAdmin(admin.ModelAdmin):
    list_display = ('name', 'department', 'manager', 'coordinator', 'is_active', 'tenant')
    list_filter = ('is_active', 'department')
    search_fields = ('name',)


@admin.register(LeadCampaign)
class LeadCampaignAdmin(admin.ModelAdmin):
    list_display = ('name', 'group', 'status', 'target_cold_calls', 'target_approvals', 'locked_by_manager')
    list_filter = ('status', 'locked_by_manager')
    search_fields = ('name',)


@admin.register(CampaignStageTemplate)
class CampaignStageTemplateAdmin(admin.ModelAdmin):
    list_display = ('name', 'order', 'campaign', 'group', 'is_required')


@admin.register(Lead)
class LeadAdmin(admin.ModelAdmin):
    list_display = ('name', 'phone', 'email', 'company', 'status', 'campaign', 'locked_by_manager')
    list_filter = ('status', 'latest_call_outcome', 'locked_by_manager')
    search_fields = ('name', 'phone', 'email', 'company')


@admin.register(LeadCallLog)
class LeadCallLogAdmin(admin.ModelAdmin):
    list_display = ('lead', 'caller', 'outcome', 'called_at')
    list_filter = ('outcome',)


@admin.register(LeadStageProgress)
class LeadStageProgressAdmin(admin.ModelAdmin):
    list_display = ('lead', 'stage_name', 'order', 'status', 'locked_by_manager')
    list_filter = ('status', 'locked_by_manager')


@admin.register(GroupActivityLog)
class GroupActivityLogAdmin(admin.ModelAdmin):
    list_display = ('group', 'action', 'actor', 'actor_role', 'created_at')
    list_filter = ('action', 'actor_role')
