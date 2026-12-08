from rest_framework import permissions

from lead_ops.permissions import get_active_tenant, is_admin_or_hr
from subscription.services import get_tenant_entitlements


class HasCRMAccess(permissions.BasePermission):
    message = 'Your subscription does not include Cenvora CRM.'

    def has_permission(self, request, view):
        user = request.user
        if not get_active_tenant(user):
            return False
        return get_tenant_entitlements(user).get('has_crm', False)


class HasERPAccess(permissions.BasePermission):
    message = 'Your subscription does not include Cenvora ERP.'

    def has_permission(self, request, view):
        user = request.user
        if not get_active_tenant(user):
            return False
        return get_tenant_entitlements(user).get('has_erp', False)


class IsCRMTenantMember(permissions.BasePermission):
    """Allow authenticated users belonging to an active tenant with CRM entitlement."""

    def has_permission(self, request, view):
        user = request.user
        if not get_active_tenant(user):
            return False
        return get_tenant_entitlements(user).get('has_crm', False)


class IsCRMManagerOrAdmin(permissions.BasePermission):
    """Allow admin, hr, or manager roles with CRM entitlement for configuration endpoints."""

    def has_permission(self, request, view):
        user = request.user
        if not get_active_tenant(user):
            return False
        if not get_tenant_entitlements(user).get('has_crm', False):
            return False
        if request.method in permissions.SAFE_METHODS:
            return True
        return is_admin_or_hr(user) or getattr(user, 'role', None) == 'manager'
