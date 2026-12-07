from django.db.models import Q

from hr.models import Employee
from lead_ops.services.activity_log import log_group_activity


def get_eligible_active_employees(group, employee_ids=None):
    qs = Employee.objects.filter(
        tenant=group.tenant,
        status='active',
        user__isnull=False,
    ).filter(
        Q(lead_groups=group) | Q(coordinated_lead_groups=group)
    ).distinct().order_by('employee_code', 'id')

    if employee_ids:
        qs = qs.filter(id__in=employee_ids)
    return list(qs)


def auto_distribute_leads(campaign, leads, employees, actor, target_field='assigned_caller'):
    if not employees:
        raise ValueError('No active user-linked employees available for distribution.')
    if not leads:
        return {'distributed_count': 0, 'assignments': {}}

    assignments = {str(emp.id): 0 for emp in employees}
    updated_leads = []
    num_employees = len(employees)

    for idx, lead in enumerate(leads):
        emp = employees[idx % num_employees]
        setattr(lead, target_field, emp)
        if target_field == 'assigned_caller' and lead.status == 'new':
            lead.status = 'cold_call_assigned'
        lead.updated_by = actor if getattr(actor, 'is_authenticated', False) else None
        updated_leads.append(lead)
        assignments[str(emp.id)] += 1

    fields_to_update = [target_field, 'updated_by', 'updated_at']
    if target_field == 'assigned_caller':
        fields_to_update.append('status')

    for lead in updated_leads:
        lead.save(update_fields=fields_to_update)

    log_group_activity(
        group=campaign.group,
        actor=actor,
        action='lead_assigned',
        campaign=campaign,
        details={
            'mode': 'auto_distribute',
            'target_field': target_field,
            'distributed_count': len(updated_leads),
            'assignments': assignments,
        },
    )

    return {
        'distributed_count': len(updated_leads),
        'assignments': assignments,
    }


def manual_distribute_leads(campaign, leads, allocations, actor, target_field='assigned_caller'):
    """Distribute leads manually according to explicit per-employee count allocations."""
    if not allocations:
        raise ValueError('At least one employee allocation is required.')
    if not leads:
        return {'distributed_count': 0, 'assignments': {}}

    assignments = {}
    updated_leads = []
    lead_idx = 0
    total_leads = len(leads)

    for alloc in allocations:
        if lead_idx >= total_leads:
            break
        emp = alloc['employee']
        count = alloc.get('count')
        if count is None:
            batch = leads[lead_idx:]
        else:
            count = max(0, int(count))
            batch = leads[lead_idx:lead_idx + count]
        lead_idx += len(batch)

        emp_key = str(emp.id)
        assignments[emp_key] = assignments.get(emp_key, 0) + len(batch)
        for lead in batch:
            setattr(lead, target_field, emp)
            if target_field == 'assigned_caller' and lead.status == 'new':
                lead.status = 'cold_call_assigned'
            lead.updated_by = actor if getattr(actor, 'is_authenticated', False) else None
            updated_leads.append(lead)

    if not updated_leads:
        return {'distributed_count': 0, 'assignments': {}}

    fields_to_update = [target_field, 'updated_by', 'updated_at']
    if target_field == 'assigned_caller':
        fields_to_update.append('status')

    for lead in updated_leads:
        lead.save(update_fields=fields_to_update)

    log_group_activity(
        group=campaign.group,
        actor=actor,
        action='lead_assigned',
        campaign=campaign,
        details={
            'mode': 'manual_distribute',
            'target_field': target_field,
            'distributed_count': len(updated_leads),
            'assignments': assignments,
        },
    )

    return {
        'distributed_count': len(updated_leads),
        'assignments': assignments,
    }
