import logging
from datetime import timedelta
from decimal import Decimal

from celery import shared_task
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from crm.meta_client import (
    MetaAPIError,
    MetaCircuitOpenError,
    fetch_campaign_insights,
    fetch_leadgen_data,
)
from crm.meta_crypto import decrypt_meta_token

logger = logging.getLogger(__name__)


def _parse_lead_fields(field_data: list[dict] | None) -> dict:
    """Normalize Meta field_data array into structured CRM lead fields."""
    raw = {}
    for entry in field_data or []:
        key = (entry.get('name') or '').strip().lower()
        values = entry.get('values') or []
        val = str(values[0]).strip() if values else ''
        if key:
            raw[key] = val

    full_name = (
        raw.get('full_name')
        or raw.get('name')
        or ' '.join(p for p in [raw.get('first_name', ''), raw.get('last_name', '')] if p).strip()
        or 'Meta Lead'
    )
    phone = raw.get('phone_number') or raw.get('phone') or raw.get('mobile') or ''
    email = (raw.get('email') or raw.get('work_email') or '').lower()
    company = raw.get('company_name') or raw.get('company') or ''
    return {
        'name': full_name[:150],
        'phone': phone[:30],
        'email': email[:254],
        'company': company[:150],
        'raw': raw,
    }


@shared_task(
    bind=True,
    queue='crm_high',
    autoretry_for=(MetaCircuitOpenError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=5,
)
def process_meta_leadgen_event(self, event_id: str) -> dict:
    """Fetch a Meta leadgen record and idempotently ingest it into Lead Ops or Deals Pipeline."""
    from crm.models import (
        ActivityLog,
        Contact,
        Deal,
        MetaAdConnection,
        MetaLeadWebhookEvent,
        PipelineStage,
        normalize_phone,
    )
    from lead_ops.models import Lead

    event = MetaLeadWebhookEvent.objects.select_related('connection', 'tenant').filter(id=event_id).first()
    if not event:
        return {'status': 'event_not_found'}
    if event.status in ('processed', 'duplicate'):
        return {'status': event.status}

    connection = event.connection or MetaAdConnection.objects.select_related(
        'tenant', 'target_campaign', 'target_pipeline', 'assign_to_group'
    ).filter(page_id=event.page_id, status='active').first()

    if not connection or connection.status != 'active':
        event.status = 'failed'
        event.error_message = 'No active MetaAdConnection found for this Page.'
        event.save(update_fields=['status', 'error_message'])
        return {'status': 'no_connection'}

    event.connection = connection
    event.tenant = connection.tenant
    event.status = 'processing'
    event.attempts = (event.attempts or 0) + 1
    event.save(update_fields=['connection', 'tenant', 'status', 'attempts'])

    try:
        page_token = decrypt_meta_token(connection.encrypted_page_token)
        lead_payload = fetch_leadgen_data(event.leadgen_id, page_token)
    except MetaAPIError as exc:
        if exc.is_token_expired:
            connection.status = 'token_expired'
            connection.last_error = exc.message
            connection.save(update_fields=['status', 'last_error', 'updated_at'])
            event.status = 'failed'
            event.error_message = f'Token expired: {exc.message}'
            event.save(update_fields=['status', 'error_message'])
            return {'status': 'token_expired'}
        if exc.is_permanent:
            event.status = 'failed'
            event.error_message = exc.message
            event.save(update_fields=['status', 'error_message'])
            return {'status': 'failed_permanent', 'error': exc.message}
        event.status = 'received'
        event.error_message = exc.message
        event.save(update_fields=['status', 'error_message'])
        raise self.retry(exc=exc, countdown=min(300, (2 ** self.request.retries) * 5))
    except ValueError as exc:
        event.status = 'failed'
        event.error_message = str(exc)
        event.save(update_fields=['status', 'error_message'])
        return {'status': 'decrypt_failed'}

    parsed = _parse_lead_fields(lead_payload.get('field_data'))
    norm_phone = normalize_phone(parsed['phone'])
    campaign_name = lead_payload.get('campaign_name') or ''
    ad_name = lead_payload.get('ad_name') or ''
    event.form_id = event.form_id or str(lead_payload.get('form_id') or '')
    event.ad_id = event.ad_id or str(lead_payload.get('ad_id') or '')
    event.campaign_id = event.campaign_id or str(lead_payload.get('campaign_id') or '')

    with transaction.atomic():
        assigned_emp = None
        if connection.assign_to_group_id:
            members = list(connection.assign_to_group.members.filter(status='active').order_by('id'))
            if members:
                idx = (event.attempts + Lead.objects.filter(campaign=connection.target_campaign).count()) % len(members)
                assigned_emp = members[idx]

        meta_context = {
            'source': 'meta_ads',
            'page_id': event.page_id,
            'leadgen_id': event.leadgen_id,
            'form_id': event.form_id,
            'ad_id': event.ad_id,
            'ad_name': ad_name,
            'campaign_id': event.campaign_id,
            'campaign_name': campaign_name,
            'raw': parsed['raw'],
        }

        created_lead = None
        created_contact = None
        created_deal = None
        dedup_note = ''

        if connection.target_type == 'lead_campaign' and connection.target_campaign_id:
            # Duplicate policy: attach activity to existing Lead in same campaign instead of duplicating.
            existing_lead = None
            if norm_phone:
                existing_lead = Lead.objects.filter(
                    campaign=connection.target_campaign,
                    phone__endswith=norm_phone[-10:],
                ).first()
            if not existing_lead and parsed['email']:
                existing_lead = Lead.objects.filter(
                    campaign=connection.target_campaign,
                    email__iexact=parsed['email'],
                ).first()

            if existing_lead:
                created_lead = existing_lead
                dedup_note = ' (matched existing lead)'
                ActivityLog.objects.create(
                    tenant=connection.tenant,
                    activity_type='system',
                    subject=f"Meta Ad Lead re-submitted: {campaign_name or ad_name or 'Meta Form'}",
                    body=f"Matched existing lead {existing_lead.name} from Meta leadgen_id={event.leadgen_id}.",
                    lead=existing_lead,
                    metadata=meta_context,
                )
            else:
                created_lead = Lead.objects.create(
                    tenant=connection.tenant,
                    campaign=connection.target_campaign,
                    name=parsed['name'],
                    phone=parsed['phone'][:50],
                    email=parsed['email'],
                    company=parsed['company'],
                    source='meta_ads',
                    assigned_caller=assigned_emp,
                    metadata=meta_context,
                )
                ActivityLog.objects.create(
                    tenant=connection.tenant,
                    activity_type='system',
                    subject=f"New Meta Ad Lead: {parsed['name']}",
                    body=f"Captured from Meta Lead Form ({campaign_name or connection.page_name}).",
                    lead=created_lead,
                    metadata=meta_context,
                )
        else:
            # Route to Deals Pipeline: match/create Contact + create Deal.
            if norm_phone:
                created_contact = Contact.objects.filter(
                    tenant=connection.tenant,
                    normalized_phone=norm_phone,
                ).first()
            if not created_contact and parsed['email']:
                created_contact = Contact.objects.filter(
                    tenant=connection.tenant,
                    email__iexact=parsed['email'],
                ).first()
            if not created_contact:
                parts = parsed['name'].split(' ', 1)
                created_contact = Contact.objects.create(
                    tenant=connection.tenant,
                    first_name=parts[0][:100],
                    last_name=(parts[1][:100] if len(parts) > 1 else ''),
                    phone=parsed['phone'][:30],
                    email=parsed['email'],
                    source='meta_ads',
                )
            else:
                dedup_note = ' (matched existing contact)'

            stage = None
            if connection.target_pipeline_id:
                stage = PipelineStage.objects.filter(
                    pipeline=connection.target_pipeline,
                    is_won=False,
                    is_lost=False,
                ).order_by('position').first()
            if connection.target_pipeline_id and stage:
                created_deal = Deal.objects.create(
                    tenant=connection.tenant,
                    pipeline=connection.target_pipeline,
                    stage=stage,
                    contact=created_contact,
                    title=f"{parsed['name']} — {campaign_name or 'Meta Lead'}"[:200],
                    source='meta_ads',
                    metadata=meta_context,
                )
            ActivityLog.objects.create(
                tenant=connection.tenant,
                activity_type='system',
                subject=f"Meta Ad Lead{dedup_note}: {parsed['name']}",
                body=f"Captured from Meta Lead Form ({campaign_name or connection.page_name}).",
                contact=created_contact,
                deal=created_deal,
                metadata=meta_context,
            )

        event.created_lead = created_lead
        event.created_contact = created_contact
        event.created_deal = created_deal
        event.status = 'processed'
        event.error_message = ''
        event.processed_at = timezone.now()
        event.save(
            update_fields=[
                'form_id',
                'ad_id',
                'campaign_id',
                'created_lead',
                'created_contact',
                'created_deal',
                'status',
                'error_message',
                'processed_at',
            ]
        )
        connection.last_lead_at = timezone.now()
        connection.last_error = ''
        connection.save(update_fields=['last_lead_at', 'last_error', 'updated_at'])

    return {
        'status': 'processed',
        'lead_id': str(created_lead.id) if created_lead else None,
        'contact_id': str(created_contact.id) if created_contact else None,
        'deal_id': str(created_deal.id) if created_deal else None,
    }


@shared_task(
    bind=True,
    queue='crm_low',
    autoretry_for=(MetaCircuitOpenError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def sync_meta_insights_daily(self, connection_id: str | None = None, days_back: int = 7) -> dict:
    """Pull daily campaign spend/impressions/clicks/leads from Meta Ads Insights API."""
    from crm.models import MetaAdConnection, MetaAdInsightDaily

    qs = MetaAdConnection.objects.filter(status='active').exclude(ad_account_id='')
    if connection_id:
        qs = qs.filter(id=connection_id)

    until = timezone.now().date()
    since = until - timedelta(days=max(1, min(days_back, 90)))
    synced_rows = 0

    for conn in qs:
        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            rows = fetch_campaign_insights(
                conn.ad_account_id,
                user_token,
                since.isoformat(),
                until.isoformat(),
            )
        except MetaAPIError as exc:
            logger.warning('Failed Meta insights sync for conn=%s: %s', conn.id, exc.message)
            if exc.is_token_expired:
                conn.status = 'token_expired'
            conn.last_error = exc.message
            conn.save(update_fields=['status', 'last_error', 'updated_at'])
            continue
        except ValueError as exc:
            logger.warning('Token decrypt failed for conn=%s: %s', conn.id, exc)
            continue

        for row in rows:
            actions = row.get('actions') or []
            lead_count = 0
            for act in actions:
                if act.get('action_type') in ('lead', 'onsite_conversion.lead_grouped'):
                    try:
                        lead_count = max(lead_count, int(act.get('value') or 0))
                    except (TypeError, ValueError):
                        pass
            MetaAdInsightDaily.objects.update_or_create(
                connection=conn,
                date=row.get('date_start') or until.isoformat(),
                meta_campaign_id=str(row.get('campaign_id') or 'unknown'),
                defaults={
                    'tenant': conn.tenant,
                    'meta_campaign_name': str(row.get('campaign_name') or '')[:255],
                    'currency': str(row.get('account_currency') or 'INR')[:8],
                    'spend': Decimal(str(row.get('spend') or '0')),
                    'impressions': int(row.get('impressions') or 0),
                    'clicks': int(row.get('clicks') or 0),
                    'leads_count': lead_count,
                },
            )
            synced_rows += 1

        conn.last_insights_sync_at = timezone.now()
        conn.last_error = ''
        conn.save(update_fields=['last_insights_sync_at', 'last_error', 'updated_at'])

    return {'status': 'ok', 'synced_rows': synced_rows}
