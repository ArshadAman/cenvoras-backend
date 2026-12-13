from rest_framework.permissions import BasePermission


def has_mcp_scope(request, required_scope: str) -> bool:
    """
    For JWT (web app) sessions, return True so normal RBAC governs access.
    For MCP/scoped tokens, require the specific scope on top of normal RBAC.
    """
    token = getattr(request, 'mcp_token', None)
    if token is None:
        return True
    return token.has_scope(required_scope)


class RequireMCPScope(BasePermission):
    """DRF permission enforcing Token Scope ∩ User RBAC Role."""
    required_scope = ''

    def has_permission(self, request, view):
        scope = getattr(view, 'required_mcp_scope', self.required_scope)
        if not scope:
            return True
        return has_mcp_scope(request, scope)


def user_has_mcp_plan(user) -> bool:
    """
    MCP / AI Connectors are included in Pro & Business plans.
    Returns True for staff/superusers or active Pro/Business/Enterprise plans.
    """
    if not user or not user.is_authenticated:
        return False
    if getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False):
        return True

    # Resolve tenant owner for staff/manager sub-accounts
    owner = getattr(user, 'active_tenant', None) or getattr(user, 'parent_user', None) or user
    sub = getattr(owner, 'subscription', None)
    if sub is None:
        return False

    status = str(getattr(sub, 'status', '')).lower()
    if status not in ('active', 'trialing', 'trial'):
        return False

    plan = getattr(sub, 'plan', None)
    plan_name = str(getattr(plan, 'name', '') or getattr(plan, 'code', '') or '').lower()
    return any(tier in plan_name for tier in ('pro', 'business', 'enterprise', 'growth'))
