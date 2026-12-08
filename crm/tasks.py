import hashlib
import logging
import time
from datetime import timedelta

from celery import shared_task
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from requests.exceptions import RequestException

logger = logging.getLogger(__name__)


def compute_lead_idempotency_key(form_id: str, phone: str, email: str, now_ts: float | None = None) -> str:
    """Compute a 5-minute-bucketed SHA-256 idempotency key for lead ingestion."""
    ts = int((now_ts if now_ts is not None else time.time()) // 300)
    raw = f"{form_id}:{(phone or '').strip()}:{(email or '').strip().lower()}:{ts}"
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


@shared_task(
    bind=True,
    queue='crm_high',
    autoretry_for=(RequestException, TimeoutError),
    retry_backoff=True,
    max_retries=5,
)
def ingest_webhook_lead_task(
    self,
    payload: dict,
    form_id: str,
    source_ip: str = '',
):
    """Ingest a public WebForm submission or external webhook lead idempotently."""
    from crm.models import ActivityLog, Contact, Deal, PipelineStage, WebForm, normalize_phone
    from lead_ops.models import Lead

    data = payload.get('data') if isinstance(payload.get('data'), dict) else payload
    utm = payload.get('utm') if isinstance(payload.get('utm'), dict) else {}

    name = (data.get('name') or data.get('full_name') or data.get('first_name') or 'Web Lead').strip()
    phone = (data.get('phone') or data.get('mobile') or '').strip()
    email = (data.get('email') or '').strip().lower()
    company = (data.get('company') or data.get('account_name') or '').strip()
    source = (utm.get('source') or data.get('source') or 'webform')[:60]

    idem_key = compute_lead_idempotency_key(form_id, normalize_phone(phone), email)
    if not cache.add(f"crm:ingest:{idem_key}", 1, timeout=300):
        logger.info('Skipping duplicate webform/webhook ingestion form=%s key=%s', form_id, idem_key)
        return {'status': 'duplicate_skipped'}

    with transaction.atomic():
        form = WebForm.objects.select_related(
            'tenant',
            'target_campaign',
            'target_pipeline',
            'assign_to_group',
        ).filter(id=form_id, is_active=True).first()
        if not form:
            return {'status': 'form_not_found'}

        WebForm.objects.filter(pk=form.pk).update(submissions_count=F('submissions_count') + 1)

        assigned_emp = None
        if form.assign_to_group_id:
            members = list(form.assign_to_group.members.filter(status='active').order_by('id'))
            if members:
                idx = form.submissions_count % len(members)
                assigned_emp = members[idx]

        created_lead = None
        if form.target_type == 'lead_campaign' and form.target_campaign_id:
            created_lead = Lead.objects.create(
                campaign=form.target_campaign,
                name=name[:150],
                phone=phone[:20],
                email=email,
                company=company[:150],
                source=source,
                assigned_to=assigned_emp,
                metadata={'utm': utm, 'source_ip': source_ip, 'raw': data},
            )
            ActivityLog.objects.create(
                tenant=form.tenant,
                activity_type='system',
                subject=f"Captured lead via {form.name}",
                metadata={'utm': utm, 'form_id': str(form.id)},
                lead=created_lead,
            )
            return {'status': 'created_lead', 'lead_id': str(created_lead.id)}

        parts = name.split(None, 1)
        contact = Contact.objects.create(
            tenant=form.tenant,
            first_name=parts[0][:100],
            last_name=parts[1][:100] if len(parts) > 1 else '',
            email=email,
            phone=phone[:20],
            source=source,
            owner=form.tenant,
        )
        deal = None
        if form.target_type == 'deal_pipeline' and form.target_pipeline_id:
            first_stage = (
                PipelineStage.objects.filter(pipeline=form.target_pipeline, is_won=False, is_lost=False)
                .order_by('order')
                .first()
            )
            if first_stage:
                deal = Deal.objects.create(
                    tenant=form.tenant,
                    pipeline=form.target_pipeline,
                    stage=first_stage,
                    primary_contact=contact,
                    title=f"{name} - {form.name}"[:200],
                    owner=form.tenant,
                    assigned_employee=assigned_emp,
                    source=source,
                )

        ActivityLog.objects.create(
            tenant=form.tenant,
            activity_type='system',
            subject=f"Captured inquiry via {form.name}",
            metadata={'utm': utm, 'form_id': str(form.id)},
            contact=contact,
            deal=deal,
        )
        return {'status': 'created_crm', 'contact_id': str(contact.id), 'deal_id': str(deal.id) if deal else None}


@shared_task(bind=True, queue='crm_high', ignore_result=True)
def dispatch_task_reminders(self):
    """Send 15-minute pre-due reminders for pending CRM Tasks."""
    from crm.models import Task
    from hr.models import EmployeeNotification

    now = timezone.now()
    horizon = now + timedelta(minutes=15)
    due_tasks = list(
        Task.objects.filter(
            status='pending',
            reminder_15m_sent=False,
            due_at__lte=horizon,
        )
        .select_related('assigned_employee', 'tenant')[:500]
    )
    if not due_tasks:
        return {'reminded': 0}

    notifications = []
    task_ids = []
    for task in due_tasks:
        task_ids.append(task.id)
        if task.assigned_employee_id:
            notifications.append(
                EmployeeNotification(
                    tenant=task.tenant,
                    employee=task.assigned_employee,
                    title=f"Upcoming CRM Task: {task.title}",
                    message=f"Due at {task.due_at.strftime('%H:%M')} ({task.get_task_type_display()})",
                    notification_type='task_reminder',
                )
            )
    if notifications:
        EmployeeNotification.objects.bulk_create(notifications, batch_size=200)
    Task.objects.filter(id__in=task_ids).update(reminder_15m_sent=True)
    return {'reminded': len(task_ids)}


@shared_task(bind=True, queue='crm_low', ignore_result=True)
def flag_rotten_deals(self):
    """Flag open deals whose last_activity_at exceeds stage.rotten_days."""
    from crm.models import Deal

    now = timezone.now()
    open_deals = (
        Deal.objects.filter(status='open', is_deleted=False, is_rotten=False)
        .select_related('stage')
        .only('id', 'last_activity_at', 'stage__rotten_days')[:1000]
    )
    rotten_ids = []
    for deal in open_deals:
        days = getattr(deal.stage, 'rotten_days', 14) or 14
        if deal.last_activity_at and (now - deal.last_activity_at) > timedelta(days=days):
            rotten_ids.append(deal.id)
    if rotten_ids:
        Deal.objects.filter(id__in=rotten_ids).update(is_rotten=True)
    return {'flagged_rotten': len(rotten_ids)}


@shared_task(bind=True, queue='crm_low', ignore_result=True)
def send_onboarding_drip_emails(self):
    """Evaluate Day 0/1/3/7/14 CRM onboarding drip windows (system emails only)."""
    from crm.models import CRMSettings

    now = timezone.now()
    milestones = (1, 3, 7, 14)
    queued = 0
    for day in milestones:
        window_start = (now - timedelta(days=day)).replace(hour=0, minute=0, second=0, microsecond=0)
        window_end = window_start + timedelta(days=1)
        qs = CRMSettings.objects.filter(
            tenant__date_joined__gte=window_start,
            tenant__date_joined__lt=window_end,
            tenant__is_active=True,
        ).select_related('tenant')
        for setting in qs:
            logger.info('CRM onboarding drip day=%s tenant=%s', day, setting.tenant_id)
            queued += 1
    return {'evaluated': queued}


@shared_task(
    bind=True,
    queue='crm_high',
    autoretry_for=(RequestException, TimeoutError),
    retry_backoff=True,
    max_retries=5,
)
def send_crm_whatsapp_task(
    self,
    tenant_id: str,
    activity_id: str,
    recipient_phone: str,
    message_body: str,
):
    """
    Dispatch a WhatsApp Business API message using the tenant's integration config
    and record the delivery metadata on the corresponding ActivityLog.
    """
    from crm.models import ActivityLog

    # Placeholder for tenant-configured WhatsApp Business API client in integration/
    logger.info(
        'CRM WhatsApp API dispatch queued tenant=%s activity=%s phone=%s',
        tenant_id,
        activity_id,
        recipient_phone,
    )
    ActivityLog.objects.filter(id=activity_id, tenant_id=tenant_id).update(
        metadata={
            'delivery_mode': 'whatsapp_api',
            'status': 'queued',
            'processed_at': timezone.now().isoformat(),
        }
    )
    return {'status': 'queued', 'activity_id': activity_id}
