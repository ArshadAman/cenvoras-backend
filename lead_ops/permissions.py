from django.db.models import Q
from rest_framework import permissions

from hr.models import Employee
from lead_ops.models import EmployeeGroup, Lead, LeadCampaign, LeadStageProgress


SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS')


def get_active_tenant(user):
    if not user or not getattr(user, 'is_authenticated', False):
        return None
    return getattr(user, 'active_tenant', user)


def get_employee_for_user(user):
    if not user or not getattr(user, 'is_authenticated', False):
        return None
    tenant = get_active_tenant(user)
    return Employee.objects.filter(user=user, tenant=tenant, status='active').first()


def is_admin_or_hr(user):
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    return getattr(user, 'is_superuser', False) or getattr(user, 'role', None) in ('admin', 'hr')


def is_group_manager(user, group):
    if is_admin_or_hr(user):
        return True
    if not user or not getattr(user, 'is_authenticated', False) or group is None:
        return False
    return group.manager_id == user.id


def is_group_coordinator(user, group):
    if not user or not getattr(user, 'is_authenticated', False) or group is None or not group.is_active:
        return False
    emp = get_employee_for_user(user)
    return bool(emp and group.coordinator_id == emp.id)


def is_group_member(user, group):
    if not user or not getattr(user, 'is_authenticated', False) or group is None or not group.is_active:
        return False
    emp = get_employee_for_user(user)
    if not emp:
        return False
    if group.coordinator_id == emp.id:
        return True
    return group.members.filter(id=emp.id).exists()


def has_lead_ops_portal_access(user):
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    role = getattr(user, 'role', None)
    if is_admin_or_hr(user) or role == 'manager':
        return True
    if role == 'employee':
        emp = get_employee_for_user(user)
        if not emp:
            return False
        if emp.department_id and getattr(emp.department, 'lead_ops_enabled', False):
            return True
        tenant = get_active_tenant(user)
        return EmployeeGroup.objects.filter(
            tenant=tenant,
            is_active=True,
        ).filter(Q(coordinator=emp) | Q(members=emp)).exists()
    return False


def resolve_group_from_obj(obj):
    if isinstance(obj, EmployeeGroup):
        return obj
    if isinstance(obj, LeadCampaign):
        return obj.group
    if isinstance(obj, Lead):
        return obj.campaign.group
    if isinstance(obj, LeadStageProgress):
        return obj.lead.campaign.group
    return getattr(obj, 'group', None)


class LeadOpsPermission(permissions.BasePermission):
    """
    Role- and object-level permission for Lead Operations:
    - Admin / HR: full tenant access.
    - Group Manager: full access to groups they manage (cannot change group.manager).
    - Coordinator: manage campaigns/leads/stages in their group unless locked_by_manager=True;
      cannot modify EmployeeGroup settings/roles or approve beyond target cap.
    - Group Employee: read group campaigns/leads, log calls & update stages for assigned leads
      unless locked_by_manager=True.
    - Non-group employees / salesman / accountant: denied.
    """

    message = "You do not have permission to perform this Lead Operations action."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False

        role = getattr(user, 'role', None)
        if role in ('salesman', 'accountant'):
            self.message = "Your role does not have access to Lead Operations."
            return False

        if is_admin_or_hr(user) or role == 'manager':
            return True

        if role == 'employee':
            if not has_lead_ops_portal_access(user):
                self.message = "You are not assigned to a Lead Operations department or active group."
                return False
            return True

        return False

    def has_object_permission(self, request, view, obj):
        user = request.user
        tenant = get_active_tenant(user)
        obj_tenant_id = getattr(obj, 'tenant_id', None)
        if obj_tenant_id is not None and tenant is not None and obj_tenant_id != tenant.id:
            return False

        if is_admin_or_hr(user):
            return True

        group = resolve_group_from_obj(obj)
        if group is None:
            return False

        if group.manager_id == user.id:
            return True

        if is_group_coordinator(user, group):
            if request.method in SAFE_METHODS:
                return True
            if isinstance(obj, EmployeeGroup):
                self.message = "Coordinators cannot modify group settings or roles."
                return False
            if request.method == 'DELETE':
                self.message = "Coordinators cannot delete records; only the Group Manager or Admin can."
                return False
            if getattr(obj, 'locked_by_manager', False):
                self.message = "This item is locked by the Group Manager."
                return False
            return True

        if is_group_member(user, group):
            if request.method in SAFE_METHODS:
                return True
            emp = get_employee_for_user(user)
            if isinstance(obj, Lead):
                if getattr(obj, 'locked_by_manager', False):
                    self.message = "This lead is locked by the Group Manager."
                    return False
                action = getattr(view, 'action', None)
                if action in ('log_call', 'submit_approval') and obj.assigned_caller_id == emp.id:
                    return True
                if action == 'update_stage' and obj.assigned_closer_id == emp.id:
                    return True
                self.message = "Employees can only update calls or stages on leads assigned to them."
                return False
            self.message = "Group members cannot modify campaigns or groups."
            return False

        return False
