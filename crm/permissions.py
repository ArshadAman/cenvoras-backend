from rest_framework import permissions

from lead_ops.permissions import get_active_tenant, is_admin_or_hr


class IsCRMTenantMember(permissions.BasePermission):
    """Allow authenticated users belonging to an active tenant."""

    def has_permission(self, request, view):
        return bool(get_active_tenant(request.user))


class IsCRMManagerOrAdmin(permissions.BasePermission):
    """Allow admin, hr, or manager roles for CRM configuration endpoints."""

    def has_permission(self, request, view):
        user = request.user
        if not get_active_tenant(user):
            return False
        if request.method in permissions.SAFE_METHODS:
            return True
        return is_admin_or_hr(user) or getattr(user, 'role', None) == 'manager'
