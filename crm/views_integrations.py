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
    create_ad,
    create_ad_campaign,
    create_ad_creative,
    create_ad_set,
    create_lead_form,
    create_lookalike_audience,
    delete_meta_object,
    exchange_code_for_token,
    exchange_long_lived_token,
    fetch_ad_account_pixels,
    fetch_ad_accounts,
    fetch_ad_level_insights,
    fetch_ad_sets,
    fetch_ads,
    fetch_me,
    fetch_page_lead_forms,
    fetch_pages,
    get_ad_account_health,
    get_meta_config,
    search_targeting,
    subscribe_page_leadgen,
    unsubscribe_page_leadgen,
    update_campaign_or_adset,
    upload_ad_image,
    upload_ad_video,
    verify_webhook_signature,
)
from crm.meta_crypto import decrypt_meta_token, encrypt_meta_token
from crm.models import (
    ActivityLog,
    Deal,
    MetaAdConnection,
    MetaAdInsightDaily,
    MetaAdMediaAsset,
    MetaAutomationRule,
    MetaConversionEvent,
    MetaCustomAudience,
    MetaLeadFormMapping,
    MetaLeadWebhookEvent,
    MetaManagedCampaign,
    Pipeline,
)
from crm.permissions import IsCRMManagerOrAdmin, IsCRMTenantMember
from crm.serializers_integrations import (
    MetaAdConnectionSerializer,
    MetaAdMediaAssetSerializer,
    MetaAutomationRuleSerializer,
    MetaConnectAssetSerializer,
    MetaConversionEventSerializer,
    MetaCustomAudienceSerializer,
    MetaLeadFormMappingSerializer,
    MetaLeadWebhookEventSerializer,
    MetaManagedCampaignSerializer,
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


def _frontend_inbox_redirect(params: dict) -> HttpResponseRedirect:
    base = get_meta_config()['frontend_base_url']
    return HttpResponseRedirect(f"{base}/crm/inbox?{urlencode(params)}")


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
        purpose = (request.query_params.get('purpose') or 'ads').strip().lower()
        channel = (request.query_params.get('channel') or 'messenger').strip().lower()
        if channel not in ('whatsapp', 'instagram', 'messenger'):
            channel = 'messenger'

        state = secrets.token_urlsafe(32)
        cache.set(
            f'{OAUTH_STATE_PREFIX}{state}',
            {
                'tenant_id': str(tenant.id),
                'user_id': str(request.user.id),
                'purpose': purpose,
                'channel': channel,
            },
            timeout=OAUTH_STATE_TTL,
        )
        if purpose == 'inbox':
            from crm.meta_client import META_INBOX_OAUTH_SCOPES
            return Response({'auth_url': build_oauth_url(state, scopes=META_INBOX_OAUTH_SCOPES)})
        return Response({'auth_url': build_oauth_url(state)})


class MetaOAuthCallbackAPIView(APIView):
    """Handle Meta OAuth redirect, exchange long-lived token, and store selectable assets in Redis."""

    permission_classes = [AllowAny]

    def get(self, request):
        state = request.query_params.get('state', '')
        code = request.query_params.get('code', '')
        error = request.query_params.get('error')

        state_data = None
        if state:
            cache_key = f'{OAUTH_STATE_PREFIX}{state}'
            state_data = cache.get(cache_key)
            cache.delete(cache_key)  # single-use nonce

        is_inbox = bool(state_data and state_data.get('purpose') == 'inbox')
        redirect_fn = _frontend_inbox_redirect if is_inbox else (
            lambda p: _frontend_settings_redirect({'tab': 'integrations', **p})
        )

        if error:
            return redirect_fn({'meta_error': error[:100]})

        if not state or not code:
            return redirect_fn({'meta_error': 'missing_params'})

        if not state_data:
            return redirect_fn({'meta_error': 'invalid_state'})

        try:
            short_tok = exchange_code_for_token(code)
            long_tok = exchange_long_lived_token(short_tok.get('access_token', ''))
            user_token = long_tok.get('access_token') or short_tok.get('access_token') or ''
            expires_in = int(long_tok.get('expires_in') or 5184000)
            me = fetch_me(user_token)
            pages = fetch_pages(user_token)

            # Unified Inbox Messaging OAuth: create real ChannelAccount(s) and return to /crm/inbox
            if state_data.get('purpose') == 'inbox':
                import json as _json
                import requests as _requests
                from crm.models_helpdesk import ChannelAccount

                inbox_channel = state_data.get('channel') or 'messenger'
                created_count = 0
                for p in pages:
                    page_id = str(p.get('id') or '')
                    if not page_id:
                        continue
                    page_name = str(p.get('name') or f'{inbox_channel.title()} Page')
                    page_token = p.get('access_token') or user_token
                    ch_obj, _ = ChannelAccount.objects.update_or_create(
                        tenant_id=state_data['tenant_id'],
                        channel=inbox_channel,
                        identifier=page_id,
                        defaults={'name': page_name, 'is_active': True},
                    )
                    ch_obj.set_credentials(_json.dumps({'page_access_token': page_token}))
                    cfg_meta = {'page_id': page_id}
                    if inbox_channel == 'instagram':
                        try:
                            ig_resp = _requests.get(
                                f'https://graph.facebook.com/v21.0/{page_id}',
                                params={
                                    'fields': 'instagram_business_account{id,username}',
                                    'access_token': page_token,
                                },
                                timeout=5,
                            ).json()
                            ig_acct = ig_resp.get('instagram_business_account') or {}
                            if ig_acct.get('id'):
                                cfg_meta['ig_account_id'] = str(ig_acct['id'])
                                cfg_meta['ig_username'] = str(ig_acct.get('username') or '')
                        except Exception as ig_exc:
                            logger.warning('IG account lookup skipped for %s: %s', page_id, ig_exc)
                    ch_obj.config_json = cfg_meta
                    ch_obj.save(update_fields=['credentials_encrypted', 'config_json'])
                    # Auto-subscribe the Page to Cenvora's single shared Meta webhook (non-fatal)
                    try:
                        sub_resp = _requests.post(
                            f'https://graph.facebook.com/v21.0/{page_id}/subscribed_apps',
                            params={'subscribed_fields': 'messages', 'access_token': page_token},
                            timeout=5,
                        )
                        if sub_resp.status_code >= 400:
                            logger.warning('Page webhook auto-subscribe failed for %s: %s %s', page_id, sub_resp.status_code, sub_resp.text[:300])
                    except Exception as sub_exc:
                        logger.warning('Page webhook auto-subscribe skipped for %s: %s', page_id, sub_exc)
                    created_count += 1
                if created_count == 0:
                    return _frontend_inbox_redirect({'meta_error': 'no_pages_found'})
                return _frontend_inbox_redirect({'connected': inbox_channel, 'count': created_count})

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
            if state_data.get('purpose') == 'inbox':
                return _frontend_inbox_redirect({'meta_error': 'oauth_failed'})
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

    @action(detail=True, methods=['post'], url_path='forms/create')
    def create_form(self, request, pk=None):
        conn = self.get_object()
        tenant = get_active_tenant(request.user)
        name = str(request.data.get('name') or '').strip()
        if not name:
            return Response({'detail': 'Form name is required.'}, status=status.HTTP_400_BAD_REQUEST)

        questions = request.data.get('questions') or [
            {'type': 'FULL_NAME', 'key': 'full_name'},
            {'type': 'PHONE', 'key': 'phone_number'},
            {'type': 'EMAIL', 'key': 'email'},
        ]
        privacy_url = str(request.data.get('privacy_url') or 'https://cenvora.co.in/privacy').strip()
        try:
            page_token = decrypt_meta_token(conn.encrypted_page_token)
            res = create_lead_form(conn.page_id, page_token, name, questions, privacy_url)
            form_id = str(res.get('id') or '')
            mapping = None
            if form_id:
                mapping = MetaLeadFormMapping.objects.create(
                    tenant=tenant,
                    connection=conn,
                    meta_form_id=form_id,
                    meta_form_name=name[:255],
                    meta_form_status='ACTIVE',
                    target_type=conn.target_type,
                    target_campaign=conn.target_campaign,
                    target_pipeline=conn.target_pipeline,
                    assign_to_group=conn.assign_to_group,
                )
            ActivityLog.objects.create(
                tenant=tenant,
                actor=request.user,
                activity_type='system',
                subject=f'Created Meta Lead Form: {name}',
                body=f'Form ID {form_id} on {conn.page_name or conn.page_id}',
            )
            return Response(
                {
                    'form_id': form_id,
                    'mapping': MetaLeadFormMappingSerializer(mapping).data if mapping else None,
                },
                status=status.HTTP_201_CREATED,
            )
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            err_payload = {'detail': str(exc)}
            if new_status == 'ACTIVE' and conn.ad_account_id:
                try:
                    health = get_ad_account_health(conn.ad_account_id, user_token)
                    acct_status = health.get('account_status')
                    has_funding = bool(health.get('funding_source_details'))
                    if (acct_status is not None and acct_status != 1) or not has_funding:
                        clean_act = str(conn.ad_account_id).replace('act_', '')
                        err_payload['billing_issue'] = True
                        err_payload['billing_url'] = f'https://adsmanager.facebook.com/adsmanager/manage/billing?act={clean_act}'
                        if not has_funding:
                            err_payload['detail'] = f"{err_payload['detail']} (No active payment method found on Ad Account — add billing in Meta Ads Manager.)"
                        elif acct_status == 3:
                            err_payload['detail'] = f"{err_payload['detail']} (Ad Account has an unsettled balance — pay in Meta Billing to go live.)"
                except Exception:
                    pass
            return Response(err_payload, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='launch-campaign')
    def launch_campaign(self, request, pk=None):
        """Idempotent 4-step Meta Campaign -> Ad Set -> Creative -> Ad launcher (PAUSED default)."""
        from decimal import Decimal, InvalidOperation

        conn = self.get_object()
        tenant = get_active_tenant(request.user)
        if not conn.ad_account_id:
            return Response(
                {'detail': 'No Meta Ad Account is linked to this Page. Please add an Ad Account first.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        idempotency_key = str(request.data.get('idempotency_key') or '').strip()
        if not idempotency_key:
            idempotency_key = secrets.token_hex(16)

        existing = MetaManagedCampaign.objects.filter(idempotency_key=idempotency_key, tenant=tenant).first()
        if existing:
            return Response(MetaManagedCampaignSerializer(existing).data, status=status.HTTP_200_OK)

        lock_key = f'crm:meta:launch:{tenant.id}:{idempotency_key}'
        if not cache.add(lock_key, 1, timeout=120):
            return Response(
                {'detail': 'Campaign launch already in progress.'},
                status=status.HTTP_409_CONFLICT,
            )

        name = str(request.data.get('name') or '').strip()
        goal = str(request.data.get('goal') or 'leads').strip().lower()
        headline = str(request.data.get('headline') or name).strip()
        message = str(request.data.get('message') or '').strip()
        cta_type = str(request.data.get('cta_type') or 'GET_QUOTE').strip()
        link_url = str(request.data.get('link_url') or 'https://cenvora.co.in').strip()
        lead_form_id = str(request.data.get('lead_form_id') or '').strip()
        start_date = request.data.get('start_date') or None
        end_date = request.data.get('end_date') or None

        if not name or not message:
            cache.delete(lock_key)
            return Response({'detail': 'Campaign name and primary ad text are required.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            daily_budget = Decimal(str(request.data.get('daily_budget') or '0'))
        except (InvalidOperation, ValueError):
            cache.delete(lock_key)
            return Response({'detail': 'Invalid daily budget amount.'}, status=status.HTTP_400_BAD_REQUEST)

        if daily_budget <= 0:
            cache.delete(lock_key)
            return Response({'detail': 'Daily budget must be greater than 0.'}, status=status.HTTP_400_BAD_REQUEST)
        if daily_budget > conn.max_daily_budget:
            cache.delete(lock_key)
            return Response(
                {'detail': f'Daily budget ₹{daily_budget} exceeds your safety cap of ₹{conn.max_daily_budget}/day.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Validate uploaded creative image (<= 8MB, JPG/PNG/WEBP) if supplied.
        image_file = request.FILES.get('image')
        image_bytes = None
        image_filename = ''
        if image_file:
            if image_file.size > 8 * 1024 * 1024:
                cache.delete(lock_key)
                return Response({'detail': 'Creative image must be 8 MB or smaller.'}, status=status.HTTP_400_BAD_REQUEST)
            if image_file.content_type not in ('image/jpeg', 'image/png', 'image/webp'):
                cache.delete(lock_key)
                return Response({'detail': 'Creative image must be JPG, PNG, or WEBP.'}, status=status.HTTP_400_BAD_REQUEST)
            image_bytes = image_file.read()
            image_filename = image_file.name

        # Build targeting JSON safely.
        countries = request.data.get('countries') or ['IN']
        if isinstance(countries, str):
            countries = [c.strip().upper() for c in countries.split(',') if c.strip()] or ['IN']
        targeting = {
            'geo_locations': {'countries': countries},
            'age_min': int(request.data.get('age_min') or 18),
            'age_max': int(request.data.get('age_max') or 65),
        }
        custom_aud_id = str(request.data.get('custom_audience_id') or '').strip()
        if custom_aud_id:
            targeting['custom_audiences'] = [{'id': custom_aud_id}]

        objective_map = {
            'leads': ('OUTCOME_LEADS', 'LEAD_GENERATION'),
            'traffic': ('OUTCOME_TRAFFIC', 'LINK_CLICKS'),
            'whatsapp': ('OUTCOME_ENGAGEMENT', 'CONVERSATIONS'),
        }
        objective, opt_goal = objective_map.get(goal, ('OUTCOME_LEADS', 'LEAD_GENERATION'))
        daily_budget_paise = int(daily_budget * 100)

        meta_campaign_id = ''
        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            image_hash = ''
            if image_bytes:
                image_hash = upload_ad_image(conn.ad_account_id, user_token, image_bytes, image_filename)

            cmp_res = create_ad_campaign(conn.ad_account_id, user_token, name, objective=objective, status='PAUSED')
            meta_campaign_id = str(cmp_res.get('id') or '')

            adset_res = create_ad_set(
                conn.ad_account_id,
                user_token,
                meta_campaign_id,
                f'{name} - Ad Set',
                daily_budget_paise,
                targeting,
                optimization_goal=opt_goal,
                page_id=conn.page_id,
                start_time=f'{start_date}T00:00:00+0530' if start_date else None,
                end_time=f'{end_date}T23:59:59+0530' if end_date else None,
                status='PAUSED',
            )
            meta_adset_id = str(adset_res.get('id') or '')

            creative_res = create_ad_creative(
                conn.ad_account_id,
                user_token,
                conn.page_id,
                f'{name} - Creative',
                message=message,
                headline=headline,
                cta_type=cta_type,
                image_hash=image_hash,
                link_url=link_url,
                lead_form_id=lead_form_id,
            )
            meta_creative_id = str(creative_res.get('id') or '')

            ad_res = create_ad(
                conn.ad_account_id,
                user_token,
                meta_adset_id,
                meta_creative_id,
                f'{name} - Ad',
                status='PAUSED',
            )
            meta_ad_id = str(ad_res.get('id') or '')

            managed = MetaManagedCampaign.objects.create(
                tenant=tenant,
                connection=conn,
                created_by=request.user,
                idempotency_key=idempotency_key,
                name=name,
                goal=goal,
                status='PAUSED',
                daily_budget=daily_budget,
                currency='INR',
                start_date=start_date,
                end_date=end_date,
                meta_campaign_id=meta_campaign_id,
                meta_adset_id=meta_adset_id,
                meta_creative_id=meta_creative_id,
                meta_ad_id=meta_ad_id,
                meta_form_id=lead_form_id,
                targeting_summary=targeting,
                creative_preview={'headline': headline, 'message': message, 'cta_type': cta_type},
            )
            ActivityLog.objects.create(
                tenant=tenant,
                actor=request.user,
                activity_type='system',
                subject=f'Launched Meta Campaign (PAUSED): {name}',
                body=f'Daily budget ₹{daily_budget}/day · Campaign ID {meta_campaign_id}',
            )
            return Response(MetaManagedCampaignSerializer(managed).data, status=status.HTTP_201_CREATED)
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            if meta_campaign_id:
                try:
                    user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
                    delete_meta_object(meta_campaign_id, user_token)
                except Exception:
                    pass
            MetaManagedCampaign.objects.create(
                tenant=tenant,
                connection=conn,
                created_by=request.user,
                idempotency_key=idempotency_key,
                name=name,
                goal=goal,
                status='FAILED',
                daily_budget=daily_budget,
                error_message=str(exc),
            )
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        finally:
            cache.delete(lock_key)

    @action(detail=True, methods=['get', 'post'], url_path='media')
    def media(self, request, pk=None):
        """List or upload reusable ad images (<=8MB) and videos (<=100MB)."""
        conn = self.get_object()
        tenant = get_active_tenant(request.user)
        if request.method == 'GET':
            assets = MetaAdMediaAsset.objects.filter(connection=conn, tenant=tenant)[:60]
            return Response({'assets': MetaAdMediaAssetSerializer(assets, many=True).data})

        if not conn.ad_account_id:
            return Response({'detail': 'Ad Account is required to upload ad media.'}, status=status.HTTP_400_BAD_REQUEST)

        upload = request.FILES.get('file')
        if not upload:
            return Response({'detail': 'file is required.'}, status=status.HTTP_400_BAD_REQUEST)

        ctype = (upload.content_type or '').lower()
        is_image = ctype in ('image/jpeg', 'image/png', 'image/webp')
        is_video = ctype in ('video/mp4', 'video/quicktime')
        if not is_image and not is_video:
            return Response({'detail': 'Allowed formats: JPG, PNG, WEBP, MP4, MOV.'}, status=status.HTTP_400_BAD_REQUEST)
        if is_image and upload.size > 8 * 1024 * 1024:
            return Response({'detail': 'Image must be 8 MB or smaller.'}, status=status.HTTP_400_BAD_REQUEST)
        if is_video and upload.size > 100 * 1024 * 1024:
            return Response({'detail': 'Video must be 100 MB or smaller.'}, status=status.HTTP_400_BAD_REQUEST)

        raw_bytes = upload.read()
        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            if is_image:
                img_hash = upload_ad_image(conn.ad_account_id, user_token, raw_bytes, upload.name)
                asset = MetaAdMediaAsset.objects.create(
                    tenant=tenant,
                    connection=conn,
                    media_type='image',
                    filename=upload.name[:255],
                    mime_type=ctype,
                    file_size=upload.size,
                    meta_image_hash=img_hash,
                )
            else:
                vid_id = upload_ad_video(conn.ad_account_id, user_token, raw_bytes, upload.name)
                asset = MetaAdMediaAsset.objects.create(
                    tenant=tenant,
                    connection=conn,
                    media_type='video',
                    filename=upload.name[:255],
                    mime_type=ctype,
                    file_size=upload.size,
                    meta_video_id=vid_id,
                )
            return Response(MetaAdMediaAssetSerializer(asset).data, status=status.HTTP_201_CREATED)
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            err_payload = {'detail': str(exc)}
            if new_status == 'ACTIVE' and conn.ad_account_id:
                try:
                    health = get_ad_account_health(conn.ad_account_id, user_token)
                    acct_status = health.get('account_status')
                    has_funding = bool(health.get('funding_source_details'))
                    if (acct_status is not None and acct_status != 1) or not has_funding:
                        clean_act = str(conn.ad_account_id).replace('act_', '')
                        err_payload['billing_issue'] = True
                        err_payload['billing_url'] = f'https://adsmanager.facebook.com/adsmanager/manage/billing?act={clean_act}'
                        if not has_funding:
                            err_payload['detail'] = f"{err_payload['detail']} (No active payment method found on Ad Account — add billing in Meta Ads Manager.)"
                        elif acct_status == 3:
                            err_payload['detail'] = f"{err_payload['detail']} (Ad Account has an unsettled balance — pay in Meta Billing to go live.)"
                except Exception:
                    pass
            return Response(err_payload, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='launch-studio')
    def launch_studio(self, request, pk=None):
        """Atomic/compensated multi-Ad-Set + multi-Ad Campaign Studio launcher (CBO/ABO, Carousel/Video/Image)."""
        from decimal import Decimal, InvalidOperation

        conn = self.get_object()
        tenant = get_active_tenant(request.user)
        if not conn.ad_account_id:
            return Response({'detail': 'No Meta Ad Account linked.'}, status=status.HTTP_400_BAD_REQUEST)

        idempotency_key = str(request.data.get('idempotency_key') or '').strip() or secrets.token_hex(16)
        existing = MetaManagedCampaign.objects.filter(idempotency_key=idempotency_key, tenant=tenant).first()
        if existing:
            return Response(MetaManagedCampaignSerializer(existing).data, status=status.HTTP_200_OK)

        lock_key = f'crm:meta:launch:{tenant.id}:{idempotency_key}'
        if not cache.add(lock_key, 1, timeout=120):
            return Response({'detail': 'Campaign launch already in progress.'}, status=status.HTTP_409_CONFLICT)

        name = str(request.data.get('name') or '').strip()
        goal = str(request.data.get('goal') or 'leads').strip().lower()
        budget_mode = 'CBO' if str(request.data.get('budget_mode') or 'ABO').upper() == 'CBO' else 'ABO'
        special_cats = request.data.get('special_ad_categories') or []
        adsets_input = request.data.get('adsets') or []

        if not name or not isinstance(adsets_input, list) or len(adsets_input) == 0:
            cache.delete(lock_key)
            return Response({'detail': 'Campaign name and at least 1 Ad Set are required.'}, status=status.HTTP_400_BAD_REQUEST)

        # Pre-flight validation per Meta Marketing API rules (avoid creating & rolling back orphan campaigns).
        for aset in adsets_input:
            for ad_item in aset.get('ads') or []:
                if goal == 'leads' and not str(ad_item.get('lead_form_id') or '').strip():
                    cache.delete(lock_key)
                    return Response(
                        {'detail': 'Leads campaigns require an Instant Lead Form. Select or create one in Step 3 before launching.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                has_media = bool(
                    str(ad_item.get('image_hash') or '').strip()
                    or str(ad_item.get('video_id') or '').strip()
                    or (isinstance(ad_item.get('carousel_cards'), list) and len(ad_item.get('carousel_cards')) >= 2)
                )
                if not has_media:
                    cache.delete(lock_key)
                    return Response(
                        {'detail': 'Please upload or select an image/video creative in Step 3 before launching.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        try:
            if budget_mode == 'CBO':
                total_daily_budget = Decimal(str(request.data.get('daily_budget') or '0'))
            else:
                total_daily_budget = sum(Decimal(str(a.get('daily_budget') or '0')) for a in adsets_input)
        except (InvalidOperation, ValueError):
            cache.delete(lock_key)
            return Response({'detail': 'Invalid daily budget value.'}, status=status.HTTP_400_BAD_REQUEST)

        if total_daily_budget <= 0 or total_daily_budget > conn.max_daily_budget:
            cache.delete(lock_key)
            return Response(
                {'detail': f'Combined daily budget ₹{total_daily_budget} must be between ₹1 and your cap of ₹{conn.max_daily_budget}/day.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        objective_map = {
            'leads': ('OUTCOME_LEADS', 'LEAD_GENERATION'),
            'sales': ('OUTCOME_SALES', 'OFFSITE_CONVERSIONS'),
            'traffic': ('OUTCOME_TRAFFIC', 'LINK_CLICKS'),
            'whatsapp': ('OUTCOME_ENGAGEMENT', 'CONVERSATIONS'),
            'awareness': ('OUTCOME_AWARENESS', 'REACH'),
        }
        objective, default_opt_goal = objective_map.get(goal, ('OUTCOME_LEADS', 'LEAD_GENERATION'))

        meta_campaign_id = ''
        created_tree = []
        first_adset_id = ''
        first_creative_id = ''
        first_ad_id = ''

        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            cmp_res = create_ad_campaign(
                conn.ad_account_id,
                user_token,
                name,
                objective=objective,
                status='PAUSED',
                special_ad_categories=special_cats,
                daily_budget_paise=int(total_daily_budget * 100) if budget_mode == 'CBO' else None,
            )
            meta_campaign_id = str(cmp_res.get('id') or '')

            for idx, aset in enumerate(adsets_input):
                aset_name = str(aset.get('name') or f'{name} - Ad Set {idx + 1}')
                aset_budget_paise = None
                if budget_mode == 'ABO':
                    aset_budget_paise = int(Decimal(str(aset.get('daily_budget') or '500')) * 100)

                targeting = {
                    'geo_locations': aset.get('geo_locations') or {'countries': ['IN']},
                    'age_min': int(aset.get('age_min') or 18),
                    'age_max': int(aset.get('age_max') or 65),
                }
                if aset.get('genders'):
                    targeting['genders'] = aset['genders']
                if aset.get('interests'):
                    targeting['flexible_spec'] = [{'interests': aset['interests']}]
                if aset.get('custom_audiences'):
                    targeting['custom_audiences'] = [{'id': aid} for aid in aset['custom_audiences']]
                if aset.get('excluded_custom_audiences'):
                    targeting['excluded_custom_audiences'] = [{'id': aid} for aid in aset['excluded_custom_audiences']]
                if aset.get('placements_mode') == 'manual':
                    if aset.get('publisher_platforms'):
                        targeting['publisher_platforms'] = aset['publisher_platforms']
                    if aset.get('facebook_positions'):
                        targeting['facebook_positions'] = aset['facebook_positions']
                    if aset.get('instagram_positions'):
                        targeting['instagram_positions'] = aset['instagram_positions']

                bid_cap_paise = int(Decimal(str(aset['cost_cap'])) * 100) if aset.get('cost_cap') else None
                aset_res = create_ad_set(
                    conn.ad_account_id,
                    user_token,
                    meta_campaign_id,
                    aset_name,
                    aset_budget_paise,
                    targeting,
                    optimization_goal=aset.get('optimization_goal') or default_opt_goal,
                    page_id=conn.page_id,
                    pixel_id=conn.dataset_pixel_id if goal == 'sales' else None,
                    custom_event_type=aset.get('custom_event_type') if goal == 'sales' else None,
                    bid_amount_paise=bid_cap_paise,
                    start_time=f"{aset['start_date']}T00:00:00+0530" if aset.get('start_date') else None,
                    end_time=f"{aset['end_date']}T23:59:59+0530" if aset.get('end_date') else None,
                    status='PAUSED',
                )
                aset_id = str(aset_res.get('id') or '')
                if not first_adset_id:
                    first_adset_id = aset_id

                ad_entries = []
                for ad_idx, ad_item in enumerate(aset.get('ads') or []):
                    ad_name = str(ad_item.get('name') or f'{aset_name} - Ad {ad_idx + 1}')
                    cr_res = create_ad_creative(
                        conn.ad_account_id,
                        user_token,
                        conn.page_id,
                        f'{ad_name} Creative',
                        message=str(ad_item.get('message') or ''),
                        headline=str(ad_item.get('headline') or name),
                        cta_type=str(ad_item.get('cta_type') or 'GET_QUOTE'),
                        image_hash=str(ad_item.get('image_hash') or ''),
                        video_id=str(ad_item.get('video_id') or ''),
                        carousel_cards=ad_item.get('carousel_cards') or None,
                        link_url=str(ad_item.get('link_url') or 'https://cenvora.co.in'),
                        lead_form_id=str(ad_item.get('lead_form_id') or ''),
                    )
                    cr_id = str(cr_res.get('id') or '')
                    ad_res = create_ad(conn.ad_account_id, user_token, aset_id, cr_id, ad_name, status='PAUSED')
                    ad_id = str(ad_res.get('id') or '')
                    if not first_creative_id:
                        first_creative_id = cr_id
                    if not first_ad_id:
                        first_ad_id = ad_id
                    ad_entries.append({'ad_id': ad_id, 'creative_id': cr_id, 'name': ad_name})

                created_tree.append({'adset_id': aset_id, 'name': aset_name, 'ads': ad_entries})

            managed = MetaManagedCampaign.objects.create(
                tenant=tenant,
                connection=conn,
                created_by=request.user,
                idempotency_key=idempotency_key,
                name=name,
                goal=goal,
                budget_mode=budget_mode,
                special_ad_categories=special_cats,
                adsets_tree=created_tree,
                status='PAUSED',
                daily_budget=total_daily_budget,
                currency='INR',
                meta_campaign_id=meta_campaign_id,
                meta_adset_id=first_adset_id,
                meta_creative_id=first_creative_id,
                meta_ad_id=first_ad_id,
            )
            ActivityLog.objects.create(
                tenant=tenant,
                actor=request.user,
                activity_type='system',
                subject=f'Studio Launch ({budget_mode}, PAUSED): {name}',
                body=f'{len(created_tree)} Ad Set(s), total budget ₹{total_daily_budget}/day · Campaign {meta_campaign_id}',
            )
            return Response(MetaManagedCampaignSerializer(managed).data, status=status.HTTP_201_CREATED)
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            if meta_campaign_id:
                try:
                    user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
                    delete_meta_object(meta_campaign_id, user_token)
                except Exception:
                    pass
            MetaManagedCampaign.objects.create(
                tenant=tenant,
                connection=conn,
                created_by=request.user,
                idempotency_key=idempotency_key,
                name=name,
                goal=goal,
                budget_mode=budget_mode,
                status='FAILED',
                daily_budget=total_daily_budget,
                error_message=str(exc),
            )
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        finally:
            cache.delete(lock_key)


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

        from crm.models import AgencyPayment
        collected_rev = float(
            AgencyPayment.objects.filter(
                tenant=tenant,
                invoice__deal__source='meta_ads',
                payment_date__gte=since,
            ).aggregate(amt=Sum('amount'))['amt']
            or 0
        )
        cash_roas = round(collected_rev / total_spend, 2) if total_spend > 0 else 0.0

        return Response({
            'days': days,
            'total_spend': round(total_spend, 2),
            'total_impressions': int(agg['total_impressions'] or 0),
            'total_clicks': int(agg['total_clicks'] or 0),
            'total_leads': total_leads,
            'cost_per_lead': cpl,
            'won_revenue': round(won_rev, 2),
            'roas': roas,
            'collected_revenue': round(collected_rev, 2),
            'cash_roas': cash_roas,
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

    @action(detail=True, methods=['post'], url_path='lookalike', permission_classes=[IsCRMManagerOrAdmin])
    def lookalike(self, request, pk=None):
        aud = self.get_object()
        conn = aud.connection
        if not conn.ad_account_id:
            return Response({'detail': 'No ad account linked.'}, status=status.HTTP_400_BAD_REQUEST)
        ratio = float(request.data.get('ratio') or 0.01)
        ratio = min(max(ratio, 0.01), 0.10)
        country = str(request.data.get('country') or 'IN').upper()[:2]
        name = f"Lookalike ({int(ratio * 100)}%, {country}) - {aud.audience_name}"[:100]
        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            resp = create_lookalike_audience(
                conn.ad_account_id,
                user_token,
                aud.meta_audience_id,
                name=name,
                country=country,
                ratio=ratio,
            )
            lal_id = str(resp.get('id') or '')
            lal, _ = MetaCustomAudience.objects.get_or_create(
                connection=conn,
                stage_key=f'lal_{aud.stage_key}_{int(ratio * 100)}'[:64],
                defaults={
                    'tenant': aud.tenant,
                    'audience_name': name,
                    'meta_audience_id': lal_id,
                    'last_synced_at': timezone.now(),
                },
            )
            return Response(MetaCustomAudienceSerializer(lal).data, status=status.HTTP_201_CREATED)
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            err_payload = {'detail': str(exc)}
            if new_status == 'ACTIVE' and conn.ad_account_id:
                try:
                    health = get_ad_account_health(conn.ad_account_id, user_token)
                    acct_status = health.get('account_status')
                    has_funding = bool(health.get('funding_source_details'))
                    if (acct_status is not None and acct_status != 1) or not has_funding:
                        clean_act = str(conn.ad_account_id).replace('act_', '')
                        err_payload['billing_issue'] = True
                        err_payload['billing_url'] = f'https://adsmanager.facebook.com/adsmanager/manage/billing?act={clean_act}'
                        if not has_funding:
                            err_payload['detail'] = f"{err_payload['detail']} (No active payment method found on Ad Account — add billing in Meta Ads Manager.)"
                        elif acct_status == 3:
                            err_payload['detail'] = f"{err_payload['detail']} (Ad Account has an unsettled balance — pay in Meta Billing to go live.)"
                except Exception:
                    pass
            return Response(err_payload, status=status.HTTP_400_BAD_REQUEST)


class MetaManagedCampaignListAPIView(APIView):
    """List Cenvora-managed Meta campaigns for the active tenant."""

    permission_classes = [IsCRMTenantMember]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        qs = MetaManagedCampaign.objects.filter(tenant=tenant).select_related('connection')[:50]
        return Response({'campaigns': MetaManagedCampaignSerializer(qs, many=True).data})


class MetaCampaignControlAPIView(APIView):
    """Pause/Resume or edit Daily Budget on a Meta campaign (Admin/Manager only)."""

    permission_classes = [IsCRMManagerOrAdmin]

    def patch(self, request, meta_campaign_id):
        from decimal import Decimal, InvalidOperation

        tenant = get_active_tenant(request.user)
        managed = MetaManagedCampaign.objects.select_related('connection').filter(
            tenant=tenant,
            meta_campaign_id=meta_campaign_id,
        ).first()
        conn = managed.connection if managed else MetaAdConnection.objects.filter(
            tenant=tenant, status='active'
        ).first()
        if not conn:
            return Response({'detail': 'No active Meta connection found.'}, status=status.HTTP_404_NOT_FOUND)

        new_status = request.data.get('status')
        if new_status and new_status not in ('ACTIVE', 'PAUSED'):
            return Response({'detail': 'status must be ACTIVE or PAUSED.'}, status=status.HTTP_400_BAD_REQUEST)

        budget_paise = None
        new_budget = None
        if 'daily_budget' in request.data and request.data['daily_budget'] is not None:
            try:
                new_budget = Decimal(str(request.data['daily_budget']))
            except (InvalidOperation, ValueError):
                return Response({'detail': 'Invalid daily_budget.'}, status=status.HTTP_400_BAD_REQUEST)
            if new_budget <= 0 or new_budget > conn.max_daily_budget:
                return Response(
                    {'detail': f'Daily budget must be between ₹1 and ₹{conn.max_daily_budget}.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            budget_paise = int(new_budget * 100)

        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            if new_status:
                update_campaign_or_adset(meta_campaign_id, user_token, status=new_status)
                updated_adsets = set()
                updated_ads = set()
                if managed and isinstance(managed.adsets_tree, list):
                    for aset in managed.adsets_tree:
                        aset_id = aset.get('adset_id')
                        if aset_id and aset_id not in updated_adsets:
                            update_campaign_or_adset(aset_id, user_token, status=new_status)
                            updated_adsets.add(aset_id)
                        for ad_entry in aset.get('ads') or []:
                            ad_id = ad_entry.get('ad_id')
                            if ad_id and ad_id not in updated_ads:
                                update_campaign_or_adset(ad_id, user_token, status=new_status)
                                updated_ads.add(ad_id)
                if managed and managed.meta_adset_id and managed.meta_adset_id not in updated_adsets:
                    update_campaign_or_adset(managed.meta_adset_id, user_token, status=new_status)
                if managed and managed.meta_ad_id and managed.meta_ad_id not in updated_ads:
                    update_campaign_or_adset(managed.meta_ad_id, user_token, status=new_status)
            if budget_paise is not None and managed and managed.meta_adset_id:
                update_campaign_or_adset(managed.meta_adset_id, user_token, daily_budget_paise=budget_paise)
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            err_payload = {'detail': str(exc)}
            if new_status == 'ACTIVE' and conn.ad_account_id:
                try:
                    health = get_ad_account_health(conn.ad_account_id, user_token)
                    acct_status = health.get('account_status')
                    has_funding = bool(health.get('funding_source_details'))
                    if (acct_status is not None and acct_status != 1) or not has_funding:
                        clean_act = str(conn.ad_account_id).replace('act_', '')
                        err_payload['billing_issue'] = True
                        err_payload['billing_url'] = f'https://adsmanager.facebook.com/adsmanager/manage/billing?act={clean_act}'
                        if not has_funding:
                            err_payload['detail'] = f"{err_payload['detail']} (No active payment method found on Ad Account — add billing in Meta Ads Manager.)"
                        elif acct_status == 3:
                            err_payload['detail'] = f"{err_payload['detail']} (Ad Account has an unsettled balance — pay in Meta Billing to go live.)"
                except Exception:
                    pass
            return Response(err_payload, status=status.HTTP_400_BAD_REQUEST)

        if managed:
            if new_status:
                managed.status = new_status
            if new_budget is not None:
                managed.daily_budget = new_budget
            managed.save()

        ActivityLog.objects.create(
            tenant=tenant,
            actor=request.user,
            activity_type='system',
            subject=f'Updated Meta Campaign {meta_campaign_id}',
            body=f'status={new_status or "unchanged"}, daily_budget={new_budget or "unchanged"}',
        )
        return Response({'status': new_status or (managed.status if managed else 'ok'), 'daily_budget': str(new_budget) if new_budget is not None else None})


class MetaCampaignDuplicateAPIView(APIView):
    """Clone an existing Cenvora-managed Meta campaign as PAUSED."""

    permission_classes = [IsCRMManagerOrAdmin]

    def post(self, request, meta_campaign_id):
        tenant = get_active_tenant(request.user)
        orig = MetaManagedCampaign.objects.select_related('connection').filter(
            tenant=tenant,
            meta_campaign_id=meta_campaign_id,
        ).first()
        if not orig:
            return Response({'detail': 'Campaign not found in Cenvora.'}, status=status.HTTP_404_NOT_FOUND)
        conn = orig.connection
        new_name = f'{orig.name} (Copy)'[:200]
        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            cmp_res = create_ad_campaign(conn.ad_account_id, user_token, new_name, status='PAUSED')
            clone = MetaManagedCampaign.objects.create(
                tenant=tenant,
                connection=conn,
                created_by=request.user,
                idempotency_key=secrets.token_hex(16),
                name=new_name,
                goal=orig.goal,
                status='PAUSED',
                daily_budget=orig.daily_budget,
                currency=orig.currency,
                meta_campaign_id=str(cmp_res.get('id') or ''),
                meta_form_id=orig.meta_form_id,
                targeting_summary=orig.targeting_summary,
                creative_preview=orig.creative_preview,
            )
            return Response(MetaManagedCampaignSerializer(clone).data, status=status.HTTP_201_CREATED)
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            err_payload = {'detail': str(exc)}
            if new_status == 'ACTIVE' and conn.ad_account_id:
                try:
                    health = get_ad_account_health(conn.ad_account_id, user_token)
                    acct_status = health.get('account_status')
                    has_funding = bool(health.get('funding_source_details'))
                    if (acct_status is not None and acct_status != 1) or not has_funding:
                        clean_act = str(conn.ad_account_id).replace('act_', '')
                        err_payload['billing_issue'] = True
                        err_payload['billing_url'] = f'https://adsmanager.facebook.com/adsmanager/manage/billing?act={clean_act}'
                        if not has_funding:
                            err_payload['detail'] = f"{err_payload['detail']} (No active payment method found on Ad Account — add billing in Meta Ads Manager.)"
                        elif acct_status == 3:
                            err_payload['detail'] = f"{err_payload['detail']} (Ad Account has an unsettled balance — pay in Meta Billing to go live.)"
                except Exception:
                    pass
            return Response(err_payload, status=status.HTTP_400_BAD_REQUEST)


class MetaAdLevelInsightsAPIView(APIView):
    """Fetch ad/creative-level breakdown for a specific Meta campaign."""

    permission_classes = [IsCRMTenantMember]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        campaign_id = str(request.query_params.get('meta_campaign_id') or '').strip()
        days = max(1, min(int(request.query_params.get('days') or 30), 90))
        if not campaign_id:
            return Response({'ads': []})
        conn = MetaAdConnection.objects.filter(tenant=tenant, status='active').exclude(ad_account_id='').first()
        if not conn:
            return Response({'ads': []})
        until = timezone.now().date()
        since = until - timedelta(days=days)
        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            rows = fetch_ad_level_insights(conn.ad_account_id, user_token, campaign_id, since.isoformat(), until.isoformat())
            return Response({'ads': rows})
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            return Response({'ads': [], 'warning': str(exc)})


class MetaTargetingSearchAPIView(APIView):
    """Search Meta geolocation or interest targeting suggestions."""

    permission_classes = [IsCRMManagerOrAdmin]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        q = str(request.query_params.get('q') or '').strip()
        stype = str(request.query_params.get('type') or 'location').strip()
        if len(q) < 2:
            return Response({'results': []})
        conn = MetaAdConnection.objects.filter(tenant=tenant, status='active').first()
        if not conn:
            return Response({'results': []})
        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            return Response({'results': search_targeting(user_token, stype, q)})
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            return Response({'results': [], 'warning': str(exc)})


class MetaAdSetListAPIView(APIView):
    """Fetch live Ad Sets for the 3-tab Ads Manager Grid."""

    permission_classes = [IsCRMTenantMember]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        conn = MetaAdConnection.objects.filter(tenant=tenant, status='active').exclude(ad_account_id='').first()
        if not conn:
            return Response({'adsets': [], 'ad_account_id': ''})
        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            return Response({'adsets': fetch_ad_sets(conn.ad_account_id, user_token), 'ad_account_id': conn.ad_account_id})
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            return Response({'adsets': [], 'ad_account_id': conn.ad_account_id, 'warning': str(exc)})


class MetaAdListAPIView(APIView):
    """Fetch live Ads & Creatives for the 3-tab Ads Manager Grid."""

    permission_classes = [IsCRMTenantMember]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        conn = MetaAdConnection.objects.filter(tenant=tenant, status='active').exclude(ad_account_id='').first()
        if not conn:
            return Response({'ads': [], 'ad_account_id': ''})
        try:
            user_token = decrypt_meta_token(conn.encrypted_user_token or conn.encrypted_page_token)
            return Response({'ads': fetch_ads(conn.ad_account_id, user_token), 'ad_account_id': conn.ad_account_id})
        except (MetaAPIError, MetaCircuitOpenError, ValueError) as exc:
            return Response({'ads': [], 'ad_account_id': conn.ad_account_id, 'warning': str(exc)})


class MetaAutomationRuleViewSet(viewsets.ModelViewSet):
    """CRUD for Automated Spend-Protection & Scaling Rules."""

    serializer_class = MetaAutomationRuleSerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        return MetaAutomationRule.objects.filter(tenant=tenant).select_related('connection')

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        serializer.save(tenant=tenant)
