"""Helpers for store/warehouse-level RBAC scoping on team members."""


def get_allowed_warehouse_ids(user):
    """Return a set of allowed warehouse UUID strings, or None if unrestricted."""
    if user is None or not getattr(user, 'is_authenticated', False):
        return None
    # Root tenant admins always have access to all warehouses/stores.
    if not getattr(user, 'parent_id', None):
        return None
    perms = getattr(user, 'permissions', None) or {}
    if not isinstance(perms, dict):
        return None
    allowed = perms.get('allowed_warehouses') or []
    if not allowed:
        return None
    return {str(wid) for wid in allowed if wid}


def user_can_access_warehouse(user, warehouse_id):
    """Return True if the user is allowed to operate on the given warehouse/store."""
    if not warehouse_id:
        return True
    allowed = get_allowed_warehouse_ids(user)
    if allowed is None:
        return True
    return str(warehouse_id) in allowed
