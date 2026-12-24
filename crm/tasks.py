import csv
import hashlib
import io
import logging
import time
from datetime import timedelta

import requests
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
                metadata={'utm': utm, 'form_id': str(form.id), 'data': data},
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
            metadata={'utm': utm, 'form_id': str(form.id), 'data': data},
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


def parse_import_rows(
    raw_bytes: bytes,
    filename: str,
    column_mapping: dict[str, str] | None = None,
) -> list[dict]:
    """Parse CSV or XLSX bytes into normalized dicts using column_mapping."""
    mapping = column_mapping or {}
    lower_name = (filename or '').lower()
    raw_rows: list[dict[str, str]] = []

    if lower_name.endswith('.xlsx'):
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
        ws = wb.active
        rows_iter = ws.iter_rows(values_only=True)
        headers = [str(h).strip() if h is not None else '' for h in next(rows_iter, ())]
        for row in rows_iter:
            raw_rows.append({headers[i]: ('' if v is None else str(v).strip()) for i, v in enumerate(row) if i < len(headers) and headers[i]})
    else:
        text = raw_bytes.decode('utf-8-sig', errors='replace')
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            raw_rows.append({(k or '').strip(): (v or '').strip() for k, v in row.items() if k})

    normalized = []
    for row in raw_rows:
        mapped: dict = {'extra': {}}
        for src_col, val in row.items():
            target_field = mapping.get(src_col) or mapping.get(src_col.lower()) or src_col.lower().replace(' ', '_')
            if target_field in ('name', 'first_name', 'last_name', 'phone', 'email', 'company', 'source', 'industry', 'website', 'designation'):
                mapped[target_field] = val
            else:
                mapped['extra'][src_col] = val
        normalized.append(mapped)
    return normalized


@shared_task(
    bind=True,
    queue='crm_default',
    autoretry_for=(RequestException, TimeoutError),
    retry_backoff=True,
    max_retries=3,
)
def process_bulk_lead_import(self, import_job_id: str):
    """Stream CSV/XLSX import file in chunks of 500 rows with deduplication."""
    from crm.models import Account, Contact, ImportJob, normalize_phone
    from lead_ops.models import Lead

    job = ImportJob.objects.select_related('tenant', 'campaign').filter(id=import_job_id).first()
    if not job:
        return {'status': 'not_found'}

    job.status = 'processing'
    job.save(update_fields=['status'])

    try:
        resp = requests.get(job.file_url, timeout=30)
        resp.raise_for_status()
        rows = parse_import_rows(resp.content, job.file_url.split('?')[0], job.column_mapping)
        job.total_rows = len(rows)

        imported = 0
        skipped = 0
        errors = 0

        if job.target_entity == 'lead' and job.campaign_id:
            existing_phones = set(
                Lead.objects.filter(campaign_id=job.campaign_id).values_list('phone', flat=True)
            )
            batch = []
            for r in rows:
                name = r.get('name') or f"{r.get('first_name', '')} {r.get('last_name', '')}".strip()
                phone = r.get('phone', '')
                if not name or not phone:
                    errors += 1
                    continue
                if phone in existing_phones:
                    skipped += 1
                    continue
                existing_phones.add(phone)
                batch.append(
                    Lead(
                        campaign=job.campaign,
                        name=name[:150],
                        phone=phone[:20],
                        email=r.get('email', ''),
                        company=r.get('company', '')[:150],
                        source=r.get('source', 'csv_import')[:60],
                        metadata=r.get('extra', {}),
                    )
                )
                if len(batch) >= 500:
                    Lead.objects.bulk_create(batch, batch_size=500)
                    imported += len(batch)
                    batch.clear()
            if batch:
                Lead.objects.bulk_create(batch, batch_size=500)
                imported += len(batch)

        elif job.target_entity == 'contact':
            existing_phones = set(
                Contact.objects.filter(tenant=job.tenant, is_deleted=False)
                .exclude(normalized_phone='')
                .values_list('normalized_phone', flat=True)
            )
            batch = []
            for r in rows:
                first = r.get('first_name') or (r.get('name', '').split(None, 1)[0] if r.get('name') else '')
                if not first:
                    errors += 1
                    continue
                norm_p = normalize_phone(r.get('phone', ''))
                if norm_p and norm_p in existing_phones:
                    skipped += 1
                    continue
                if norm_p:
                    existing_phones.add(norm_p)
                batch.append(
                    Contact(
                        tenant=job.tenant,
                        first_name=first[:100],
                        last_name=r.get('last_name', '')[:100],
                        email=r.get('email', ''),
                        phone=r.get('phone', '')[:20],
                        normalized_phone=norm_p,
                        designation=r.get('designation', '')[:120],
                        source=r.get('source', 'csv_import')[:60],
                        custom_data=r.get('extra', {}),
                        owner=job.created_by or job.tenant,
                    )
                )
                if len(batch) >= 500:
                    Contact.objects.bulk_create(batch, batch_size=500)
                    imported += len(batch)
                    batch.clear()
            if batch:
                Contact.objects.bulk_create(batch, batch_size=500)
                imported += len(batch)

        elif job.target_entity == 'account':
            existing_names = set(
                n.lower()
                for n in Account.objects.filter(tenant=job.tenant, is_deleted=False).values_list('name', flat=True)
            )
            batch = []
            for r in rows:
                name = r.get('name') or r.get('company', '')
                if not name:
                    errors += 1
                    continue
                if name.lower() in existing_names:
                    skipped += 1
                    continue
                existing_names.add(name.lower())
                batch.append(
                    Account(
                        tenant=job.tenant,
                        name=name[:200],
                        industry=r.get('industry', '')[:100],
                        website=r.get('website', '')[:255],
                        phone=r.get('phone', '')[:20],
                        email=r.get('email', ''),
                        custom_data=r.get('extra', {}),
                        owner=job.created_by or job.tenant,
                    )
                )
                if len(batch) >= 500:
                    Account.objects.bulk_create(batch, batch_size=500)
                    imported += len(batch)
                    batch.clear()
            if batch:
                Account.objects.bulk_create(batch, batch_size=500)
                imported += len(batch)

        job.imported_count = imported
        job.skipped_count = skipped
        job.error_count = errors
        job.status = 'completed'
        job.completed_at = timezone.now()
        job.save()
        return {'status': 'completed', 'imported': imported, 'skipped': skipped, 'errors': errors}
    except Exception as exc:
        logger.exception('Bulk CRM import failed job=%s: %s', import_job_id, exc)
        job.status = 'failed'
        job.completed_at = timezone.now()
        job.save(update_fields=['status', 'completed_at'])
        raise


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
