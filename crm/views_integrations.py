import hmac
import json
import logging
import secrets
from datetime import timedelta
from urllib.parse import urlencode

from django.core.cache import cache
from django.db import IntegrityError
from django.db.models import Sum
from django.http import HttpResponse, HttpResponseRedirect
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from crm.meta_client import (
    MetaAPIError,
    MetaCircuitOpenError,
    build_oauth_url,
    exchange_code_for_token,
    exchange_long_lived_token,
    fetch_ad_account_pixels,
    fetch_ad_accounts,
    fetch_me,
    fetch_page_lead_forms,
    fetch_pages,
    get_meta_config,
    subscribe_page_leadgen,
    unsubscribe_page_leadgen,
    verify_webhook_signature,
)
from crm.meta_crypto import decrypt_meta_token, encrypt_meta_token
from crm.models import (
    Deal,
    MetaAdConnection,
    MetaAdInsightDaily,
    MetaConversionEvent,
    MetaCustomAudience,
    MetaLeadFormMapping,
    MetaLeadWebhookEvent,
    Pipeline,
)
from crm.permissions import IsCRMManagerOrAdmin, IsCRMTenantMember
from crm.serializers_integrations import (
    MetaAdConnectionSerializer,
    MetaConnectAssetSerializer,
    MetaConversionEventSerializer,
    MetaCustomAudienceSerializer,
    MetaLeadFormMappingSerializer,
    MetaLeadWebhookEventSerializer,
)
from crm.tasks_meta import (
    backfill_meta_form_leads_task,
    process_meta_leadgen_event,
    sync_deal_stage_to_meta_task,
    sync_meta_insights_daily,
)
from lead_ops.models import EmployeeGroup, LeadCampaign
from lead_ops.permissions import get_active_tenant

logger = logging.getLogger(__name__)

OAUTH_STATE_PREFIX = 'crm:meta:oauth:'
PENDING_SESSION_PREFIX = 'crm:meta:pending:'
OAUTH_STATE_TTL = 600
PENDING_SESSION_TTL = 900


def _frontend_settings_redirect(params: dict) -> HttpResponseRedirect:
    base = get_meta_config()['frontend_base_url']
    return HttpResponseRedirect(f"{base}/crm/settings?{urlencode(params)}")


class MetaOAuthUrlAPIView(APIView):
    """Generate a CSRF-protected Meta OAuth authorization URL bound to tenant and user."""

    permission_classes = [IsCRMManagerOrAdmin]

    def get(self, request):
        cfg = get_meta_config()
        if not cfg['app_id']:
            return Response(
                {'detail': 'META_APP_ID is not configured on the server.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        tenant = get_active_tenant(request.user)
        state = secrets.token_urlsafe(32)
        cache.set(
            f'{OAUTH_STATE_PREFIX}{state}',
            {'tenant_id': str(tenant.id), 'user_id': str(request.user.id)},
            timeout=OAUTH_STATE_TTL,
        )
        return Response({'auth_url': build_oauth_url(state)})


class MetaOAuthCallbackAPIView(APIView):
    """Handle Meta OAuth redirect, exchange long-lived token, and store selectable assets in Redis."""

    permission_classes = [AllowAny]

    def get(self, request):
        error = request.query_params.get('error')
        if error:
            return _frontend_settings_redirect({'tab': 'integrations', 'meta_error': error[:100]})

        state = request.query_params.get('state', '')
        code = request.query_params.get('code', '')
        if not state or not code:
            return _frontend_settings_redirect({'tab': 'integrations', 'meta_error': 'missing_params'})

        cache_key = f'{OAUTH_STATE_PREFIX}{state}'
        state_data = cache.get(cache_key)
        cache.delete(cache_key)  # single-use nonce
        if not state_data:
            return _frontend_settings_redirect({'tab': 'integrations', 'meta_error': 'invalid_state'})

        try:
            short_tok = exchange_code_for_token(code)
            long_tok = exchange_long_lived_token(short_tok.get('access_token', ''))
            user_token = long_tok.get('access_token') or short_tok.get('access_token') or ''
            expires_in = int(long_tok.get('expires_in') or 5184000)
            me = fetch_me(user_token)
            pages = fetch_pages(user_token)
            ad_accounts = fetch_ad_accounts(user_token)
            pixels = []
            for acct in ad_accounts[:10]:  # bounded fan-out during OAuth callback
                acct_id = str(acct.get('id') or '')
                if not acct_id:
                    continue
                try:
                    for px in fetch_ad_account_pixels(acct_id, user_token):
                        if px.get('id'):
                            pixels.append({
                                'id': str(px['id']),
                                'name': str(px.get('name') or f"Dataset {px['id']}"),
                                'ad_account_id': acct_id,
                            })
                except (MetaAPIError, MetaCircuitOpenError) as px_exc:
                    logger.info('Skipping pixel auto-fetch for %s: %s', acct_id, px_exc)
        except (MetaAPIError, MetaCircuitOpenError) as exc:
            logger.warning('Meta OAuth exchange failed: %s', exc)
            return _frontend_settings_redirect({'tab': 'integrations', 'meta_error': 'oauth_failed'})

        session_key = secrets.token_urlsafe(24)
        cache.set(
            f'{PENDING_SESSION_PREFIX}{session_key}',
            {
                'tenant_id': state_data['tenant_id'],
                'user_id': state_data['user_id'],
                'meta_user': {
                    'id': str(me.get('id') or ''),
                    'name': str(me.get('name') or ''),
                    'email': str(me.get('email') or ''),
                },
                'encrypted_user_token': encrypt_meta_token(user_token),
                'expires_in': expires_in,
                # Store encrypted page tokens server-side only; never returned to browser.
                'pages': [
                    {
                        'id': str(p.get('id') or ''),
                        'name': str(p.get('name') or ''),
                        'category': str(p.get('category') or ''),
                        'encrypted_token': encrypt_meta_token(p.get('access_token') or ''),
                    }
                    for p in pages
                    if p.get('id')
                ],
                'ad_accounts': [
                    {
                        'id': str(a.get('id') or ''),
                        'name': str(a.get('name') or ''),
                        'currency': str(a.get('currency') or 'INR'),
                    }
                    for a in ad_accounts
                    if a.get('id')
                ],
                'pixels': pixels,
            },
            timeout=PENDING_SESSION_TTL,
        )
        return _frontend_settings_redirect({'tab': 'integrations', 'meta_session': session_key})


class MetaPendingAssetsAPIView(APIView):
    """Return selectable Facebook Pages & Ad Accounts for a verified OAuth session (zero tokens)."""

    permission_classes = [IsCRMManagerOrAdmin]

    def get(self, request):
        session_key = request.query_params.get('session_key', '').strip()
        if not session_key:
            return Response({'detail': 'session_key is required.'}, status=status.HTTP_400_BAD_REQUEST)

        tenant = get_active_tenant(request.user)
        pending = cache.get(f'{PENDING_SESSION_PREFIX}{session_key}')
        if not pending or pending.get('tenant_id') != str(tenant.id):
            return Response(
                {'detail': 'Meta authorization session expired or invalid. Please reconnect.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response({
            'meta_user': pending.get('meta_user') or {},
            'pages': [
                {'id': p['id'], 'name': p['name'], 'category': p.get('category', '')}
                for p in pending.get('pages') or []
            ],
            'ad_accounts': pending.get('ad_accounts') or [],
            'pixels': pending.get('pixels') or [],
        })


class MetaAdConnectionViewSet(viewsets.ModelViewSet):
    """List, create (finalize OAuth asset link), update routing, and disconnect Meta connections."""

    serializer_class = MetaAdConnectionSerializer
    permission_classes = [IsCRMManagerOrAdmin]
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def get_permissions(self):
        if self.action in ('list', 'retrieve'):
            return [IsCRMTenantMember()]
        return [IsCRMManagerOrAdmin()]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        return MetaAdConnection.objects.filter(tenant=tenant).select_related(
            'target_campaign',
            'target_pipeline',
            'assign_to_group',
        )

    def create(self, request, *args, **kwargs):
        serializer = MetaConnectAssetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        tenant = get_active_tenant(request.user)
        pending_key = f"{PENDING_SESSION_PREFIX}{vd['session_key']}"
        pending = cache.get(pending_key)
        if not pending or pending.get('tenant_id') != str(tenant.id):
            return Response(
                {'detail': 'Meta authorization session expired. Please reconnect.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        selected_page = next((p for p in pending.get('pages') or [] if p['id'] == vd['page_id']), None)
        if not selected_page:
            return Response(
                {'detail': 'Selected Facebook Page was not found in this authorization session.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        selected_acct = None
        if vd.get('ad_account_id'):
            selected_acct = next(
                (a for a in pending.get('ad_accounts') or [] if a['id'] == vd['ad_account_id']),
                None,
            )

        # Enforce tenant isolation on routing targets.
        campaign = None
        if vd.get('target_campaign'):
            campaign = LeadCampaign.objects.filter(id=vd['target_campaign'], tenant=tenant).first()
            if not campaign:
                return Response({'detail': 'Invalid target campaign.'}, status=status.HTTP_400_BAD_REQUEST)
        pipeline = None
        if vd.get('target_pipeline'):
            pipeline = Pipeline.objects.filter(id=vd['target_pipeline'], tenant=tenant).first()
            if not pipeline:
                return Response({'detail': 'Invalid target pipeline.'}, status=status.HTTP_400_BAD_REQUEST)
        group = None
        if vd.get('assign_to_group'):
            group = EmployeeGroup.objects.filter(id=vd['assign_to_group'], tenant=tenant).first()
            if not group:
                return Response({'detail': 'Invalid employee group.'}, status=status.HTTP_400_BAD_REQUEST)

        # Attempt leadgen webhook subscription on the Page.
        webhook_ok = False
        last_err = ''
        try:
            page_token = decrypt_meta_token(selected_page['encrypted_token'])
            subscribe_page_leadgen(selected_page['id'], page_token)
            webhook_ok = True
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            last_err = f'Webhook subscribe warning: {exc}'
            logger.warning('Could not auto-subscribe page=%s to leadgen: %s', selected_page['id'], exc)

        meta_user = pending.get('meta_user') or {}
        expires_at = timezone.now() + timedelta(seconds=int(pending.get('expires_in') or 5184000))

        conn, _created = MetaAdConnection.objects.update_or_create(
            tenant=tenant,
            page_id=selected_page['id'],
            defaults={
                'connected_by': request.user,
                'meta_user_id': meta_user.get('id', ''),
                'meta_user_name': meta_user.get('name', ''),
                'meta_user_email': meta_user.get('email', ''),
                'page_name': selected_page['name'],
                'ad_account_id': (selected_acct or {}).get('id', ''),
                'ad_account_name': (selected_acct or {}).get('name', ''),
                'encrypted_page_token': selected_page['encrypted_token'],
                'encrypted_user_token': pending.get('encrypted_user_token', ''),
                'token_expires_at': expires_at,
                'webhook_subscribed': webhook_ok,
                'target_type': vd['target_type'],
                'target_campaign': campaign,
                'target_pipeline': pipeline,
                'assign_to_group': group,
                'dataset_pixel_id': vd.get('dataset_pixel_id', ''),
                'status': 'active',
                'last_error': last_err,
            },
        )
        cache.delete(pending_key)

        if conn.ad_account_id:
            sync_meta_insights_daily.delay(str(conn.id), days_back=30)

        return Response(self.get_serializer(conn).data, status=status.HTTP_201_CREATED)

    def perform_destroy(self, instance):
        if instance.encrypted_page_token and instance.webhook_subscribed:
            try:
                page_token = decrypt_meta_token(instance.encrypted_page_token)
                unsubscribe_page_leadgen(instance.page_id, page_token)
            except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
                logger.warning('Best-effort unsubscribe failed for page=%s: %s', instance.page_id, exc)
        instance.status = 'disconnected'
        instance.webhook_subscribed = False
        instance.encrypted_page_token = ''
        instance.encrypted_user_token = ''
        instance.save(
            update_fields=[
                'status',
                'webhook_subscribed',
                'encrypted_page_token',
                'encrypted_user_token',
                'updated_at',
            ]
        )

    @action(detail=True, methods=['post'], url_path='sync-insights')
    def sync_insights(self, request, pk=None):
        conn = self.get_object()
        if not conn.ad_account_id:
            return Response({'detail': 'No ad account linked to this connection.'}, status=status.HTTP_400_BAD_REQUEST)
        sync_meta_insights_daily.delay(str(conn.id), days_back=30)
        return Response({'status': 'queued'})

    @action(detail=True, methods=['get', 'put'], url_path='forms')
    def forms(self, request, pk=None):
        conn = self.get_object()
        tenant = get_active_tenant(request.user)
        if request.method == 'GET':
            live_forms = []
            warning = ''
            if conn.encrypted_page_token and conn.status == 'active':
                try:
                    page_token = decrypt_meta_token(conn.encrypted_page_token)
                    live_forms = fetch_page_lead_forms(conn.page_id, page_token)
                except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
                    warning = str(exc)
            existing = {
                m.meta_form_id: m
                for m in MetaLeadFormMapping.objects.filter(connection=conn).select_related(
                    'target_campaign', 'target_pipeline', 'assign_to_group'
                )
            }
            for lf in live_forms:
                fid = str(lf.get('id') or '')
                if not fid:
                    continue
                if fid not in existing:
                    m = MetaLeadFormMapping.objects.create(
                        tenant=tenant,
                        connection=conn,
                        meta_form_id=fid,
                        meta_form_name=str(lf.get('name') or '')[:255],
                        meta_form_status=str(lf.get('status') or 'ACTIVE')[:32],
                        target_type=conn.target_type,
                        target_campaign=conn.target_campaign,
                        target_pipeline=conn.target_pipeline,
                        assign_to_group=conn.assign_to_group,
                    )
                    existing[fid] = m
            data = MetaLeadFormMappingSerializer(existing.values(), many=True).data
            return Response({'forms': data, 'warning': warning})

        # PUT: upsert form-level routing rules
        mappings = request.data.get('mappings') or []
        if not isinstance(mappings, list):
            return Response({'detail': 'mappings must be a list.'}, status=status.HTTP_400_BAD_REQUEST)
        updated = []
        for item in mappings:
            fid = str(item.get('meta_form_id') or '').strip()
            if not fid:
                continue
            campaign = (
                LeadCampaign.objects.filter(id=item['target_campaign'], tenant=tenant).first()
                if item.get('target_campaign')
                else None
            )
            pipeline = (
                Pipeline.objects.filter(id=item['target_pipeline'], tenant=tenant).first()
                if item.get('target_pipeline')
                else None
            )
            group = (
                EmployeeGroup.objects.filter(id=item['assign_to_group'], tenant=tenant).first()
                if item.get('assign_to_group')
                else None
            )
            obj, _ = MetaLeadFormMapping.objects.update_or_create(
                connection=conn,
                meta_form_id=fid,
                defaults={
                    'tenant': tenant,
                    'meta_form_name': str(item.get('meta_form_name') or '')[:255],
                    'target_type': item.get('target_type') or 'lead_campaign',
                    'target_campaign': campaign,
                    'target_pipeline': pipeline,
                    'assign_to_group': group,
                    'is_active': bool(item.get('is_active', True)),
                },
            )
            updated.append(obj)
        return Response({'forms': MetaLeadFormMappingSerializer(updated, many=True).data})

    @action(detail=True, methods=['post'], url_path='backfill')
    def backfill(self, request, pk=None):
        conn = self.get_object()
        days = int(request.data.get('days') or 30)
        days = 90 if days >= 90 else 30
        lock_key = f'crm:meta:backfill:{conn.id}'
        if not cache.add(lock_key, 1, timeout=300):
            return Response(
                {'detail': 'A backfill job is already running for this Page. Please wait a few minutes.'},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        backfill_meta_form_leads_task.delay(str(conn.id), days=days)
        return Response({'status': 'queued', 'days': days})

    @action(detail=True, methods=['get'], url_path='pixels')
    def pixels(self, request, pk=None):
        conn = self.get_object()
        if not conn.ad_account_id or conn.status != 'active':
            return Response({'pixels': []})
        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            raw_pixels = fetch_ad_account_pixels(conn.ad_account_id, user_token)
            return Response({
                'pixels': [
                    {
                        'id': str(px['id']),
                        'name': str(px.get('name') or f"Dataset {px['id']}"),
                        'ad_account_id': conn.ad_account_id,
                    }
                    for px in raw_pixels
                    if px.get('id')
                ]
            })
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            logger.warning('Could not fetch pixels for conn=%s: %s', conn.id, exc)
            return Response({'pixels': [], 'warning': str(exc)})


class MetaWebhookAPIView(APIView):
    """Public Meta webhook receiver: GET hub.challenge verification, POST HMAC-verified fast ACK."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'crm_public'

    def get(self, request):
        mode = request.query_params.get('hub.mode', '')
        token = request.query_params.get('hub.verify_token', '')
        challenge = request.query_params.get('hub.challenge', '')
        verify_token = get_meta_config()['verify_token']
        if mode == 'subscribe' and verify_token and hmac.compare_digest(token, verify_token):
            return HttpResponse(challenge, content_type='text/plain', status=200)
        return HttpResponse('Forbidden', content_type='text/plain', status=403)

    def post(self, request):
        sig = request.headers.get('X-Hub-Signature-256', '')
        if not verify_webhook_signature(request.body, sig):
            logger.warning('Rejected Meta webhook with invalid HMAC signature')
            return Response({'detail': 'Invalid signature.'}, status=status.HTTP_403_FORBIDDEN)

        try:
            payload = json.loads(request.body.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return Response({'detail': 'Invalid JSON.'}, status=status.HTTP_400_BAD_REQUEST)

        enqueued = 0
        for entry in payload.get('entry') or []:
            page_id = str(entry.get('id') or '')
            for change in entry.get('changes') or []:
                if change.get('field') != 'leadgen':
                    continue
                val = change.get('value') or {}
                leadgen_id = str(val.get('leadgen_id') or '')
                if not page_id or not leadgen_id:
                    continue
                try:
                    evt, created = MetaLeadWebhookEvent.objects.get_or_create(
                        page_id=page_id,
                        leadgen_id=leadgen_id,
                        defaults={
                            'form_id': str(val.get('form_id') or ''),
                            'ad_id': str(val.get('ad_id') or ''),
                            'raw_payload': val,
                            'status': 'received',
                        },
                    )
                except IntegrityError:
                    continue
                if created:
                    process_meta_leadgen_event.delay(str(evt.id))
                    enqueued += 1

        return Response({'status': 'ok', 'enqueued': enqueued}, status=status.HTTP_200_OK)


class MetaWebhookEventViewSet(viewsets.ReadOnlyModelViewSet):
    """Read-only webhook delivery log with safe retry action for failed events."""

    serializer_class = MetaLeadWebhookEventSerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        qs = MetaLeadWebhookEvent.objects.filter(tenant=tenant).select_related('connection')
        evt_status = self.request.query_params.get('status')
        if evt_status:
            qs = qs.filter(status=evt_status)
        return qs[:100]

    @action(detail=True, methods=['post'], url_path='retry')
    def retry(self, request, pk=None):
        event = self.get_object()
        if event.status == 'processed':
            return Response({'detail': 'Event already processed.'}, status=status.HTTP_400_BAD_REQUEST)
        event.status = 'received'
        event.error_message = ''
        event.save(update_fields=['status', 'error_message'])
        process_meta_leadgen_event.delay(str(event.id))
        return Response({'status': 'queued', 'event_id': str(event.id)})


class MetaInsightsSummaryAPIView(APIView):
    """Aggregated Meta Ads spend, clicks, leads, CPL, and attributed Won Deal revenue (ROAS)."""

    permission_classes = [IsCRMTenantMember]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        days = int(request.query_params.get('days') or 30)
        days = max(1, min(days, 365))
        since = timezone.now().date() - timedelta(days=days)

        agg = MetaAdInsightDaily.objects.filter(tenant=tenant, date__gte=since).aggregate(
            total_spend=Sum('spend'),
            total_impressions=Sum('impressions'),
            total_clicks=Sum('clicks'),
            total_leads=Sum('leads_count'),
        )
        total_spend = float(agg['total_spend'] or 0)
        total_leads = int(agg['total_leads'] or 0)
        won_rev = float(
            Deal.objects.filter(
                tenant=tenant,
                source='meta_ads',
                stage__is_won=True,
                updated_at__date__gte=since,
            ).aggregate(rev=Sum('value'))['rev']
            or 0
        )
        cpl = round(total_spend / total_leads, 2) if total_leads > 0 else 0.0
        roas = round(won_rev / total_spend, 2) if total_spend > 0 else 0.0

        return Response({
            'days': days,
            'total_spend': round(total_spend, 2),
            'total_impressions': int(agg['total_impressions'] or 0),
            'total_clicks': int(agg['total_clicks'] or 0),
            'total_leads': total_leads,
            'cost_per_lead': cpl,
            'won_revenue': round(won_rev, 2),
            'roas': roas,
        })


class MetaInsightsCampaignsAPIView(APIView):
    """Per-campaign Meta Ads spend, impressions, clicks, leads, and CPL breakdown."""

    permission_classes = [IsCRMTenantMember]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        days = max(1, min(int(request.query_params.get('days') or 30), 365))
        since = timezone.now().date() - timedelta(days=days)

        rows = (
            MetaAdInsightDaily.objects.filter(tenant=tenant, date__gte=since)
            .values('meta_campaign_id', 'meta_campaign_name', 'currency')
            .annotate(
                spend=Sum('spend'),
                impressions=Sum('impressions'),
                clicks=Sum('clicks'),
                leads_count=Sum('leads_count'),
            )
            .order_by('-spend')
        )
        result = []
        for r in rows:
            spend = float(r['spend'] or 0)
            leads = int(r['leads_count'] or 0)
            impr = int(r['impressions'] or 0)
            clicks = int(r['clicks'] or 0)
            result.append({
                'meta_campaign_id': r['meta_campaign_id'],
                'meta_campaign_name': r['meta_campaign_name'] or r['meta_campaign_id'],
                'currency': r['currency'] or 'INR',
                'spend': round(spend, 2),
                'impressions': impr,
                'clicks': clicks,
                'ctr': round((clicks / impr) * 100, 2) if impr > 0 else 0.0,
                'leads_count': leads,
                'cost_per_lead': round(spend / leads, 2) if leads > 0 else 0.0,
            })
        return Response({'days': days, 'campaigns': result})


class MetaConversionEventViewSet(viewsets.ReadOnlyModelViewSet):
    """Read-only CAPI stage conversion log with manual retry action."""

    serializer_class = MetaConversionEventSerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        qs = MetaConversionEvent.objects.filter(tenant=tenant).select_related('deal', 'connection')
        st = self.request.query_params.get('status')
        if st:
            qs = qs.filter(status=st)
        return qs[:100]

    @action(detail=True, methods=['post'], url_path='retry')
    def retry(self, request, pk=None):
        evt = self.get_object()
        if evt.status == 'sent':
            return Response({'detail': 'Event already sent.'}, status=status.HTTP_400_BAD_REQUEST)
        if not evt.deal_id:
            return Response({'detail': 'Linked deal no longer exists.'}, status=status.HTTP_400_BAD_REQUEST)
        evt.status = 'pending'
        evt.error_message = ''
        evt.save(update_fields=['status', 'error_message'])
        sync_deal_stage_to_meta_task.delay(str(evt.deal_id), '', evt.stage_name)
        return Response({'status': 'queued', 'event_id': str(evt.id)})


class MetaCustomAudienceViewSet(viewsets.ReadOnlyModelViewSet):
    """Lists stage-synced Meta Custom Audiences per connected Ad Account."""

    serializer_class = MetaCustomAudienceSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        return MetaCustomAudience.objects.filter(tenant=tenant).select_related('connection')
