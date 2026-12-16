import hashlib
import logging
import time
from datetime import timedelta
from decimal import Decimal

from celery import shared_task
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.text import slugify

from crm.meta_client import (
    MetaAPIError,
    MetaCircuitOpenError,
    create_custom_audience,
    fetch_campaign_insights,
    fetch_form_leads,
    fetch_leadgen_data,
    fetch_page_lead_forms,
    hash_meta_email,
    hash_meta_phone,
    send_capi_events,
    update_custom_audience_users,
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
        from crm.models import MetaLeadFormMapping

        form_mapping = None
        if event.form_id:
            form_mapping = MetaLeadFormMapping.objects.select_related(
                'target_campaign', 'target_pipeline', 'assign_to_group', 'assign_to_employee'
            ).filter(
                connection=connection,
                meta_form_id=event.form_id,
                is_active=True,
            ).first()

        eff_target_type = form_mapping.target_type if form_mapping else connection.target_type
        eff_campaign = (
            form_mapping.target_campaign
            if (form_mapping and form_mapping.target_campaign_id)
            else connection.target_campaign
        )
        eff_pipeline = (
            form_mapping.target_pipeline
            if (form_mapping and form_mapping.target_pipeline_id)
            else connection.target_pipeline
        )
        eff_group = (
            form_mapping.assign_to_group
            if (form_mapping and form_mapping.assign_to_group_id)
            else connection.assign_to_group
        )
        eff_assignment_mode = (
            form_mapping.assignment_mode
            if (form_mapping and form_mapping.assignment_mode)
            else connection.assignment_mode
        ) or 'round_robin'
        eff_employee = (
            form_mapping.assign_to_employee
            if (form_mapping and form_mapping.assign_to_employee_id)
            else connection.assign_to_employee
        )

        assigned_emp = None
        if eff_assignment_mode == 'unassigned':
            assigned_emp = None
        elif eff_assignment_mode == 'specific_rep' and eff_employee:
            assigned_emp = eff_employee
        else:
            group_for_rr = eff_group or (eff_campaign.group if eff_campaign else None)
            if group_for_rr:
                members = list(group_for_rr.members.filter(status='active').order_by('id'))
                if members:
                    base_count = Lead.objects.filter(campaign=eff_campaign).count() if eff_campaign else 0
                    assigned_emp = members[(event.attempts + base_count) % len(members)]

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

        if eff_target_type == 'lead_campaign' and eff_campaign:
            # Duplicate policy: attach activity to existing Lead in same campaign instead of duplicating.
            existing_lead = None
            if norm_phone:
                existing_lead = Lead.objects.filter(
                    campaign=eff_campaign,
                    phone__endswith=norm_phone[-10:],
                ).first()
            if not existing_lead and parsed['email']:
                existing_lead = Lead.objects.filter(
                    campaign=eff_campaign,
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
                    campaign=eff_campaign,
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
            if eff_pipeline:
                stage = PipelineStage.objects.filter(
                    pipeline=eff_pipeline,
                    is_won=False,
                    is_lost=False,
                ).order_by('order').first()
            if eff_pipeline and stage:
                created_deal = Deal.objects.create(
                    tenant=connection.tenant,
                    pipeline=eff_pipeline,
                    stage=stage,
                    primary_contact=created_contact,
                    title=f"{parsed['name']} — {campaign_name or 'Meta Lead'}"[:200],
                    source='meta_ads',
                    custom_data=meta_context,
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

        if form_mapping:
            MetaLeadFormMapping.objects.filter(pk=form_mapping.pk).update(
                leads_captured=F('leads_captured') + 1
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


def _map_stage_to_capi_event(stage_name: str, is_won: bool = False, is_lost: bool = False) -> str:
    """Map a CRM pipeline stage to Meta's recommended CRM Conversions API event name."""
    if is_won:
        return 'Purchase'
    if is_lost:
        return 'LeadLost'
    low = (stage_name or '').strip().lower()
    if 'qualif' in low:
        return 'Lead'
    if 'discover' in low:
        return 'QualifiedLead'
    if 'propos' in low:
        return 'InitiateCheckout'
    if 'negotiat' in low:
        return 'AddPaymentInfo'
    return (slugify(stage_name) or 'stage_change').replace('-', '_')[:40]


def _get_or_create_stage_audience(conn, user_token: str, stage_name: str):
    from crm.models import MetaCustomAudience

    stage_key = (slugify(stage_name) or 'stage')[:64]
    existing = MetaCustomAudience.objects.filter(connection=conn, stage_key=stage_key).first()
    if existing:
        return existing

    name = f'Cenvora CRM - {stage_name}'[:100]
    resp = create_custom_audience(conn.ad_account_id, user_token, name)
    meta_id = str(resp.get('id') or '')
    if not meta_id:
        return None
    aud, _ = MetaCustomAudience.objects.get_or_create(
        connection=conn,
        stage_key=stage_key,
        defaults={
            'tenant': conn.tenant,
            'audience_name': name,
            'meta_audience_id': meta_id,
        },
    )
    return aud


@shared_task(
    bind=True,
    queue='crm_low',
    autoretry_for=(MetaCircuitOpenError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=5,
)
def sync_deal_stage_to_meta_task(
    self,
    deal_id: str,
    prev_stage_name: str = '',
    new_stage_name: str = '',
) -> dict:
    """Non-blocking real-time sync on every Deal stage move: CAPI event + Custom Audience move."""
    from crm.models import Deal, MetaAdConnection, MetaConversionEvent

    deal = Deal.objects.select_related('tenant', 'primary_contact', 'stage').filter(id=deal_id).first()
    if not deal:
        return {'status': 'deal_not_found'}

    stage_name = new_stage_name or (deal.stage.name if deal.stage else '')
    is_won = bool(deal.stage and deal.stage.is_won)
    is_lost = bool(deal.stage and deal.stage.is_lost)
    event_name = _map_stage_to_capi_event(stage_name, is_won=is_won, is_lost=is_lost)

    em_hash = hash_meta_email(deal.primary_contact.email if deal.primary_contact else '')
    ph_hash = hash_meta_phone(deal.primary_contact.phone if deal.primary_contact else '')
    leadgen_id = str((deal.custom_data or {}).get('leadgen_id') or '')

    user_data = {}
    if em_hash:
        user_data['em'] = [em_hash]
    if ph_hash:
        user_data['ph'] = [ph_hash]
    if leadgen_id:
        user_data['lead_id'] = leadgen_id

    conns = MetaAdConnection.objects.filter(tenant=deal.tenant, status='active')
    results = {'capi_sent': 0, 'audiences_updated': 0}

    for conn in conns:
        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
        except ValueError:
            continue

        # 1. Conversions API (CAPI) event if Pixel/Dataset ID is configured.
        if conn.dataset_pixel_id and user_data:
            day_bucket = timezone.now().date().isoformat()
            raw_key = f'{deal.id}:{conn.id}:{stage_name}:{day_bucket}'
            event_id = hashlib.sha256(raw_key.encode('utf-8')).hexdigest()[:40]

            capi_evt, created = MetaConversionEvent.objects.get_or_create(
                event_id=event_id,
                defaults={
                    'tenant': deal.tenant,
                    'connection': conn,
                    'deal': deal,
                    'stage_name': stage_name[:100],
                    'meta_event_name': event_name,
                    'value': Decimal(str(deal.value or 0)),
                    'currency': 'INR',
                    'status': 'pending',
                },
            )
            if created or capi_evt.status != 'sent':
                capi_evt.attempts = (capi_evt.attempts or 0) + 1
                payload = [{
                    'event_name': event_name,
                    'event_time': int(time.time()),
                    'event_id': event_id,
                    'action_source': 'system_generated',
                    'user_data': user_data,
                    'custom_data': {
                        'event_source': 'crm',
                        'lead_event_source': 'Cenvora CRM',
                        'currency': 'INR',
                        'value': float(deal.value or 0),
                    },
                }]
                try:
                    resp = send_capi_events(conn.dataset_pixel_id, user_token, payload)
                    capi_evt.status = 'sent'
                    capi_evt.response_trace_id = str(resp.get('fbtrace_id') or '')[:128]
                    capi_evt.error_message = ''
                    capi_evt.sent_at = timezone.now()
                    capi_evt.save(update_fields=['status', 'attempts', 'response_trace_id', 'error_message', 'sent_at'])
                    results['capi_sent'] += 1
                except MetaAPIError as exc:
                    capi_evt.status = 'failed'
                    capi_evt.error_message = exc.message
                    capi_evt.save(update_fields=['status', 'attempts', 'error_message'])
                    if exc.is_token_expired:
                        conn.status = 'token_expired'
                        conn.last_error = exc.message
                        conn.save(update_fields=['status', 'last_error', 'updated_at'])

        # 2. Real-time Custom Audience transition (remove old stage, add new stage).
        if conn.ad_account_id and (em_hash or ph_hash):
            schema = []
            row = []
            if em_hash:
                schema.append('EMAIL')
                row.append(em_hash)
            if ph_hash:
                schema.append('PHONE')
                row.append(ph_hash)

            try:
                if prev_stage_name and prev_stage_name != stage_name:
                    prev_aud = _get_or_create_stage_audience(conn, user_token, prev_stage_name)
                    if prev_aud:
                        update_custom_audience_users(
                            prev_aud.meta_audience_id, user_token, schema, [row], action='remove'
                        )
                        if prev_aud.member_count_est > 0:
                            prev_aud.member_count_est = prev_aud.member_count_est - 1
                        prev_aud.last_synced_at = timezone.now()
                        prev_aud.save(update_fields=['member_count_est', 'last_synced_at'])

                new_aud = _get_or_create_stage_audience(conn, user_token, stage_name)
                if new_aud:
                    update_custom_audience_users(
                        new_aud.meta_audience_id, user_token, schema, [row], action='add'
                    )
                    new_aud.member_count_est = (new_aud.member_count_est or 0) + 1
                    new_aud.last_synced_at = timezone.now()
                    new_aud.save(update_fields=['member_count_est', 'last_synced_at'])
                    results['audiences_updated'] += 1
            except MetaAPIError as exc:
                logger.warning('Meta audience sync error conn=%s: %s', conn.id, exc.message)

    return {'status': 'ok', **results}


@shared_task(
    bind=True,
    queue='crm_low',
    autoretry_for=(MetaCircuitOpenError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def backfill_meta_form_leads_task(self, connection_id: str, days: int = 30, form_id: str = '') -> dict:
    """Cursor-paginated historical lead backfill reusing MetaLeadWebhookEvent deduplication."""
    from crm.models import MetaAdConnection, MetaLeadWebhookEvent

    conn = MetaAdConnection.objects.filter(id=connection_id, status='active').first()
    if not conn:
        return {'status': 'connection_not_found'}

    try:
        page_token = decrypt_meta_token(conn.encrypted_page_token)
        forms = fetch_page_lead_forms(conn.page_id, page_token)
    except (MetaAPIError, ValueError) as exc:
        logger.warning('Backfill failed fetching forms for conn=%s: %s', conn.id, exc)
        return {'status': 'failed', 'error': str(exc)}

    if form_id:
        forms = [f for f in forms if str(f.get('id') or '') == str(form_id)]
        if not forms:
            forms = [{'id': str(form_id)}]

    since_ts = int((timezone.now() - timedelta(days=max(1, min(days, 90)))).timestamp())
    enqueued = 0

    for form in forms:
        form_id = str(form.get('id') or '')
        if not form_id:
            continue
        after = None
        for _ in range(20):  # bounded pagination cap (max 2,000 leads/form per run)
            try:
                resp = fetch_form_leads(form_id, page_token, since_ts=since_ts, after=after, limit=100)
            except MetaAPIError as exc:
                logger.warning('Backfill page error form=%s: %s', form_id, exc.message)
                break
            rows = resp.get('data') or []
            for row in rows:
                leadgen_id = str(row.get('id') or '')
                if not leadgen_id:
                    continue
                try:
                    evt, created = MetaLeadWebhookEvent.objects.get_or_create(
                        page_id=conn.page_id,
                        leadgen_id=leadgen_id,
                        defaults={
                            'tenant': conn.tenant,
                            'connection': conn,
                            'form_id': form_id,
                            'ad_id': str(row.get('ad_id') or ''),
                            'campaign_id': str(row.get('campaign_id') or ''),
                            'raw_payload': row,
                            'status': 'received',
                        },
                    )
                except IntegrityError:
                    continue
                if created:
                    process_meta_leadgen_event.delay(str(evt.id))
                    enqueued += 1

            after = (resp.get('paging') or {}).get('cursors', {}).get('after')
            if not after or not (resp.get('paging') or {}).get('next'):
                break

    return {'status': 'ok', 'enqueued': enqueued, 'forms_scanned': len(forms)}


@shared_task(
    bind=True,
    queue='crm_low',
    max_retries=2,
)
def evaluate_meta_automation_rules_task(self) -> dict:
    """Evaluate active spend-protection/scaling MetaAutomationRules against recent insights."""
    from django.db.models import Sum
    from crm.meta_client import update_campaign_or_adset
    from crm.models import (
        ActivityLog,
        MetaAdInsightDaily,
        MetaAutomationRule,
        MetaManagedCampaign,
    )

    since = timezone.now().date() - timedelta(days=7)
    rules = MetaAutomationRule.objects.select_related('connection', 'tenant').filter(
        is_active=True,
        connection__status='active',
    )
    triggered = 0

    for rule in rules:
        conn = rule.connection
        if not conn.ad_account_id:
            continue
        rows = (
            MetaAdInsightDaily.objects.filter(connection=conn, date__gte=since)
            .values('meta_campaign_id', 'meta_campaign_name')
            .annotate(
                spend=Sum('spend'),
                impressions=Sum('impressions'),
                clicks=Sum('clicks'),
                leads=Sum('leads_count'),
            )
        )
        for r in rows:
            spend = Decimal(str(r['spend'] or 0))
            if spend < rule.min_spend_guard:
                continue
            leads = int(r['leads'] or 0)
            clicks = int(r['clicks'] or 0)
            impr = int(r['impressions'] or 0)

            val = Decimal('0')
            if rule.metric == 'spend':
                val = spend
            elif rule.metric == 'cpl':
                val = (spend / Decimal(leads)) if leads > 0 else spend
            elif rule.metric == 'ctr':
                val = (Decimal(clicks) / Decimal(impr) * Decimal('100')) if impr > 0 else Decimal('0')

            breach = (val > rule.threshold) if rule.operator == 'gt' else (val < rule.threshold)
            if not breach:
                continue

            cid = r['meta_campaign_id']
            try:
                user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
                if rule.action_type == 'pause_adset':
                    update_campaign_or_adset(cid, user_token, status='PAUSED')
                    MetaManagedCampaign.objects.filter(
                        tenant=rule.tenant, meta_campaign_id=cid
                    ).update(status='PAUSED')
                elif rule.action_type == 'boost_budget_20':
                    mgd = MetaManagedCampaign.objects.filter(
                        tenant=rule.tenant, meta_campaign_id=cid
                    ).first()
                    if mgd and mgd.meta_adset_id:
                        new_budget = min(conn.max_daily_budget, mgd.daily_budget * Decimal('1.20'))
                        update_campaign_or_adset(
                            mgd.meta_adset_id,
                            user_token,
                            daily_budget_paise=int(new_budget * 100),
                        )
                        mgd.daily_budget = new_budget
                        mgd.save(update_fields=['daily_budget', 'updated_at'])
            except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
                logger.warning('Rule %s failed on campaign %s: %s', rule.id, cid, exc)
                continue

            rule.last_triggered_at = timezone.now()
            rule.trigger_count = (rule.trigger_count or 0) + 1
            rule.save(update_fields=['last_triggered_at', 'trigger_count'])
            ActivityLog.objects.create(
                tenant=rule.tenant,
                activity_type='system',
                subject=f'Meta Rule Triggered: {rule.name}',
                body=f'Campaign {r["meta_campaign_name"]} ({cid}) met {rule.metric}={round(val, 2)} -> {rule.action_type}',
            )
            triggered += 1

    return {'status': 'ok', 'triggered': triggered}


@shared_task(
    bind=True,
    queue='crm_low',
    autoretry_for=(MetaCircuitOpenError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=5,
)
def sync_invoice_payment_to_meta_capi_task(
    self,
    invoice_id: str,
    amount_paid: str,
    payment_count: int = 1,
) -> dict:
    """Fire deterministic Meta CAPI Purchase event when cash is collected on a Meta-attributed invoice."""
    from crm.models import AgencyInvoice, MetaAdConnection, MetaConversionEvent

    inv = AgencyInvoice.objects.select_related('tenant', 'deal', 'contact').filter(id=invoice_id).first()
    if not inv:
        return {'status': 'invoice_not_found'}

    contact = inv.contact or (inv.deal.primary_contact if inv.deal else None)
    em_hash = hash_meta_email(contact.email if contact else '')
    ph_hash = hash_meta_phone(contact.phone if contact else '')
    leadgen_id = ''
    if inv.deal and isinstance(inv.deal.custom_data, dict):
        meta_ctx = inv.deal.custom_data.get('meta_ads') or inv.deal.custom_data
        leadgen_id = str(meta_ctx.get('leadgen_id') or '')

    user_data = {}
    if em_hash:
        user_data['em'] = [em_hash]
    if ph_hash:
        user_data['ph'] = [ph_hash]
    if leadgen_id:
        user_data['lead_id'] = leadgen_id
    if not user_data:
        return {'status': 'no_user_data'}

    conns = MetaAdConnection.objects.filter(tenant=inv.tenant, status='active').exclude(dataset_pixel_id='')
    sent = 0
    for conn in conns:
        event_id = hashlib.sha256(f'inv:{inv.id}:{conn.id}:{payment_count}'.encode('utf-8')).hexdigest()[:40]
        capi_evt, created = MetaConversionEvent.objects.get_or_create(
            event_id=event_id,
            defaults={
                'tenant': inv.tenant,
                'connection': conn,
                'deal': inv.deal,
                'stage_name': f'Invoice Paid ({inv.invoice_number})',
                'meta_event_name': 'Purchase',
                'value': Decimal(str(amount_paid or 0)),
                'currency': inv.currency or 'INR',
                'status': 'pending',
            },
        )
        if not created and capi_evt.status == 'sent':
            continue
        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            resp = send_capi_events(
                conn.dataset_pixel_id,
                user_token,
                [{
                    'event_name': 'Purchase',
                    'event_time': int(time.time()),
                    'event_id': event_id,
                    'action_source': 'system_generated',
                    'user_data': user_data,
                    'custom_data': {
                        'event_source': 'crm',
                        'lead_event_source': 'Cenvora CRM Billing',
                        'currency': inv.currency or 'INR',
                        'value': float(Decimal(str(amount_paid or 0))),
                    },
                }],
            )
            capi_evt.status = 'sent'
            capi_evt.attempts = (capi_evt.attempts or 0) + 1
            capi_evt.response_trace_id = str(resp.get('fbtrace_id') or '')[:128]
            capi_evt.sent_at = timezone.now()
            capi_evt.save(update_fields=['status', 'attempts', 'response_trace_id', 'sent_at'])
            sent += 1
        except (MetaAPIError, ValueError) as exc:
            capi_evt.status = 'failed'
            capi_evt.attempts = (capi_evt.attempts or 0) + 1
            capi_evt.error_message = str(exc)
            capi_evt.save(update_fields=['status', 'attempts', 'error_message'])

    return {'status': 'ok', 'sent': sent}
