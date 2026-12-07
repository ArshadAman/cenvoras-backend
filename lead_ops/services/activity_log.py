from lead_ops.models import GroupActivityLog
from lead_ops.permissions import is_admin_or_hr, is_group_coordinator


def determine_actor_role(user, group=None):
    if not user or not getattr(user, 'is_authenticated', False):
        return 'employee'
    role = getattr(user, 'role', None)
    if getattr(user, 'is_superuser', False) or role == 'admin':
        return 'admin'
    if role == 'hr':
        return 'hr'
    if group is not None and group.manager_id == user.id:
        return 'manager'
    if role == 'manager':
        return 'manager'
    if group is not None and is_group_coordinator(user, group):
        return 'coordinator'
    return 'employee'


def log_group_activity(group, actor, action, campaign=None, lead=None, details=None):
    return GroupActivityLog.objects.create(
        tenant=group.tenant,
        group=group,
        campaign=campaign,
        lead=lead,
        actor=actor if getattr(actor, 'is_authenticated', False) else None,
        actor_role=determine_actor_role(actor, group=group),
        action=action,
        details=details or {},
    )


def log_manager_override(group, actor, override_action, before, after, campaign=None, lead=None):
    return GroupActivityLog.objects.create(
        tenant=group.tenant,
        group=group,
        campaign=campaign,
        lead=lead,
        actor=actor if getattr(actor, 'is_authenticated', False) else None,
        actor_role=determine_actor_role(actor, group=group),
        action='manager_override',
        details={
            'override_action': override_action,
            'before': before,
            'after': after,
        },
    )


def was_touched_by_coordinator_or_employee(obj, group):
    actor = getattr(obj, 'updated_by', None) or getattr(obj, 'created_by', None)
    if not actor:
        return False
    return not is_admin_or_hr(actor) and actor.id != group.manager_id
