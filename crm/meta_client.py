import hashlib
import hmac
import logging
import os
from urllib.parse import urlencode

import requests
from django.core.cache import cache
from requests.exceptions import RequestException, Timeout

logger = logging.getLogger(__name__)

META_GRAPH_API_VERSION = os.environ.get('META_GRAPH_API_VERSION', 'v21.0')
META_GRAPH_BASE_URL = f'https://graph.facebook.com/{META_GRAPH_API_VERSION}'
META_OAUTH_DIALOG_URL = f'https://www.facebook.com/{META_GRAPH_API_VERSION}/dialog/oauth'
DEFAULT_TIMEOUT = (3.0, 10.0)

CB_OPEN_KEY = 'crm:meta:cb:open'
CB_FAIL_KEY = 'crm:meta:cb:failures'
CB_FAILURE_THRESHOLD = 5
CB_OPEN_SECONDS = 60

META_OAUTH_SCOPES = (
    'ads_management',
    'ads_read',
    'business_management',
    'email',
    'leads_retrieval',
    'pages_manage_ads',
    'pages_manage_metadata',
    'pages_read_engagement',
    'pages_show_list',
    'public_profile',
)


class MetaCircuitOpenError(Exception):
    """Raised when the Meta Graph API circuit breaker is open."""


class MetaAPIError(Exception):
    """Structured error returned by Meta Graph API requests."""

    def __init__(self, message: str, code: int | None = None, status_code: int | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code

    @property
    def is_token_expired(self) -> bool:
        return self.code in (190, 102)

    @property
    def is_permanent(self) -> bool:
        # 4xx client errors (except rate limits 429 / Meta error codes 4, 17, 32, 613) are permanent.
        if self.code in (4, 17, 32, 613) or self.status_code == 429:
            return False
        if self.is_token_expired:
            return True
        return self.status_code is not None and 400 <= self.status_code < 500


def get_meta_config() -> dict:
    """Read Meta app configuration from environment variables."""
    return {
        'app_id': os.environ.get('META_APP_ID', '').strip(),
        'app_secret': os.environ.get('META_APP_SECRET', '').strip(),
        'verify_token': os.environ.get('META_WEBHOOK_VERIFY_TOKEN', '').strip(),
        'redirect_uri': os.environ.get(
            'META_OAUTH_REDIRECT_URI',
            'https://api.cenvora.co.in/api/crm/integrations/meta/callback/',
        ).strip(),
        'frontend_base_url': os.environ.get(
            'CRM_FRONTEND_BASE_URL',
            'https://crm.cenvora.co.in',
        ).strip().rstrip('/'),
    }


def verify_webhook_signature(raw_body: bytes, signature_header: str, app_secret: str | None = None) -> bool:
    """Verify Meta X-Hub-Signature-256 header using constant-time HMAC-SHA256 comparison."""
    secret = app_secret if app_secret is not None else get_meta_config()['app_secret']
    if not secret or not signature_header or not signature_header.startswith('sha256='):
        return False
    expected = 'sha256=' + hmac.new(
        secret.encode('utf-8'),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())


META_INBOX_OAUTH_SCOPES = [
    'pages_show_list',
    'pages_messaging',
    'pages_manage_metadata',
    'instagram_basic',
    'instagram_manage_messages',
    'whatsapp_business_management',
    'whatsapp_business_messaging',
]


def build_oauth_url(state: str, redirect_uri: str | None = None, scopes: list[str] | None = None) -> str:
    """Build the Meta OAuth dialog URL with least-privilege CRM scopes."""
    cfg = get_meta_config()
    params = {
        'client_id': cfg['app_id'],
        'redirect_uri': redirect_uri or cfg['redirect_uri'],
        'state': state,
        'scope': ','.join(scopes if scopes is not None else META_OAUTH_SCOPES),
        'response_type': 'code',
    }
    return f'{META_OAUTH_DIALOG_URL}?{urlencode(params)}'


def _check_circuit_breaker() -> None:
    if cache.get(CB_OPEN_KEY):
        raise MetaCircuitOpenError('Meta Graph API circuit breaker is open; try again shortly.')


def _record_success() -> None:
    cache.delete(CB_FAIL_KEY)


def _record_failure() -> None:
    try:
        failures = cache.incr(CB_FAIL_KEY)
    except ValueError:
        cache.set(CB_FAIL_KEY, 1, timeout=CB_OPEN_SECONDS * 2)
        failures = 1
    if failures >= CB_FAILURE_THRESHOLD:
        cache.set(CB_OPEN_KEY, 1, timeout=CB_OPEN_SECONDS)
        logger.warning('Meta Graph API circuit breaker OPENED for %ss after %s failures', CB_OPEN_SECONDS, failures)


def _graph_request(
    method: str,
    path: str,
    *,
    params: dict | None = None,
    data: dict | None = None,
    files: dict | None = None,
) -> dict:
    """Issue a bounded, circuit-breaker-protected request to the pinned Meta Graph API base URL."""
    _check_circuit_breaker()
    clean_path = '/' + path.lstrip('/')
    url = f'{META_GRAPH_BASE_URL}{clean_path}'
    try:
        resp = requests.request(
            method,
            url,
            params=params,
            data=data,
            files=files,
            timeout=DEFAULT_TIMEOUT,
        )
    except (Timeout, RequestException) as exc:
        _record_failure()
        raise MetaAPIError(f'Network error calling Meta Graph API: {exc}') from exc

    if resp.status_code >= 500:
        _record_failure()
        raise MetaAPIError(
            f'Meta Graph API upstream error ({resp.status_code}).',
            status_code=resp.status_code,
        )

    _record_success()

    try:
        payload = resp.json()
    except ValueError as exc:
        raise MetaAPIError('Invalid JSON response from Meta Graph API.', status_code=resp.status_code) from exc

    if resp.status_code >= 400 or 'error' in payload:
        err = payload.get('error') or {}
        base_msg = err.get('message') or f'Meta Graph API error ({resp.status_code}).'
        detail = err.get('error_user_msg') or err.get('error_user_title') or ''
        full_msg = f'{base_msg}: {detail}' if detail and detail not in base_msg else base_msg
        raise MetaAPIError(
            full_msg,
            code=err.get('code'),
            status_code=resp.status_code,
        )
    return payload


def exchange_code_for_token(code: str, redirect_uri: str | None = None) -> dict:
    """Exchange OAuth authorization code for a short-lived user access token."""
    cfg = get_meta_config()
    return _graph_request(
        'GET',
        '/oauth/access_token',
        params={
            'client_id': cfg['app_id'],
            'client_secret': cfg['app_secret'],
            'redirect_uri': redirect_uri or cfg['redirect_uri'],
            'code': code,
        },
    )


def exchange_long_lived_token(short_lived_token: str) -> dict:
    """Upgrade a short-lived user access token to a 60-day long-lived token."""
    cfg = get_meta_config()
    return _graph_request(
        'GET',
        '/oauth/access_token',
        params={
            'grant_type': 'fb_exchange_token',
            'client_id': cfg['app_id'],
            'client_secret': cfg['app_secret'],
            'fb_exchange_token': short_lived_token,
        },
    )


def fetch_me(user_token: str) -> dict:
    return _graph_request(
        'GET',
        '/me',
        params={'fields': 'id,name,email', 'access_token': user_token},
    )


def fetch_pages(user_token: str) -> list[dict]:
    data = _graph_request(
        'GET',
        '/me/accounts',
        params={'fields': 'id,name,access_token,category', 'limit': 100, 'access_token': user_token},
    )
    return data.get('data') or []


def fetch_ad_accounts(user_token: str) -> list[dict]:
    data = _graph_request(
        'GET',
        '/me/adaccounts',
        params={'fields': 'id,account_id,name,currency,account_status', 'limit': 100, 'access_token': user_token},
    )
    return data.get('data') or []


def fetch_ad_account_pixels(ad_account_id: str, user_token: str) -> list[dict]:
    """Fetch Meta Datasets / Pixels attached to an Ad Account."""
    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    data = _graph_request(
        'GET',
        f'/{acct}/adspixels',
        params={'fields': 'id,name,last_fired_time', 'limit': 100, 'access_token': user_token},
    )
    return data.get('data') or []


def subscribe_page_leadgen(page_id: str, page_token: str) -> dict:
    """Subscribe a Facebook Page to this app's leadgen webhook field."""
    return _graph_request(
        'POST',
        f'/{page_id}/subscribed_apps',
        data={'subscribed_fields': 'leadgen', 'access_token': page_token},
    )


def unsubscribe_page_leadgen(page_id: str, page_token: str) -> dict:
    """Remove webhook subscription for a Facebook Page."""
    return _graph_request(
        'DELETE',
        f'/{page_id}/subscribed_apps',
        params={'access_token': page_token},
    )


def fetch_leadgen_data(leadgen_id: str, page_token: str) -> dict:
    """Fetch full lead form answers for a leadgen_id."""
    return _graph_request(
        'GET',
        f'/{leadgen_id}',
        params={
            'fields': 'id,created_time,ad_id,ad_name,adset_id,campaign_id,campaign_name,form_id,field_data',
            'access_token': page_token,
        },
    )


def fetch_campaign_insights(ad_account_id: str, user_token: str, since: str, until: str) -> list[dict]:
    """Fetch daily campaign-level insights (spend, impressions, clicks, actions)."""
    import json

    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    data = _graph_request(
        'GET',
        f'/{acct}/insights',
        params={
            'level': 'campaign',
            'time_increment': 1,
            'time_range': json.dumps({'since': since, 'until': until}),
            'fields': 'campaign_id,campaign_name,spend,impressions,clicks,actions,account_currency',
            'limit': 200,
            'access_token': user_token,
        },
    )
    return data.get('data') or []


def hash_meta_email(email: str) -> str:
    """Normalize and SHA-256 hash an email address per Meta CAPI & Custom Audience spec."""
    norm = (email or '').strip().lower()
    if not norm:
        return ''
    return hashlib.sha256(norm.encode('utf-8')).hexdigest()


def hash_meta_phone(phone: str) -> str:
    """Normalize phone to digits with default Indian country code (91) and SHA-256 hash."""
    digits = ''.join(ch for ch in (phone or '') if ch.isdigit())
    if not digits:
        return ''
    if len(digits) == 10:
        digits = f'91{digits}'
    return hashlib.sha256(digits.encode('utf-8')).hexdigest()


def fetch_page_lead_forms(page_id: str, page_token: str) -> list[dict]:
    """List Instant Lead Forms belonging to a Facebook Page."""
    data = _graph_request(
        'GET',
        f'/{page_id}/leadgen_forms',
        params={
            'fields': 'id,name,status,leads_count,created_time',
            'limit': 100,
            'access_token': page_token,
        },
    )
    return data.get('data') or []


def fetch_form_leads(
    form_id: str,
    page_token: str,
    since_ts: int | None = None,
    after: str | None = None,
    limit: int = 100,
) -> dict:
    """Fetch cursor-paginated leads from a specific Meta Lead Form."""
    import json

    params = {
        'fields': 'id,created_time,ad_id,ad_name,campaign_id,campaign_name,form_id,field_data',
        'limit': min(max(limit, 1), 100),
        'access_token': page_token,
    }
    if since_ts:
        params['filtering'] = json.dumps([
            {'field': 'time_created', 'operator': 'GREATER_THAN', 'value': int(since_ts)}
        ])
    if after:
        params['after'] = after
    return _graph_request('GET', f'/{form_id}/leads', params=params)


def send_capi_events(pixel_id: str, access_token: str, events: list[dict]) -> dict:
    """Send server-side Conversions API (CAPI) events to a Meta Dataset / Pixel."""
    import json

    return _graph_request(
        'POST',
        f'/{pixel_id}/events',
        data={
            'data': json.dumps(events),
            'access_token': access_token,
        },
    )


def create_custom_audience(ad_account_id: str, user_token: str, name: str, description: str = '') -> dict:
    """Create a CRM Custom Audience inside a Meta Ad Account."""
    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    return _graph_request(
        'POST',
        f'/{acct}/customaudiences',
        data={
            'name': name[:100],
            'subtype': 'CUSTOM',
            'description': (description or 'Synced automatically by Cenvora CRM')[:200],
            'customer_file_source': 'USER_PROVIDED_ONLY',
            'access_token': user_token,
        },
    )


def update_custom_audience_users(
    meta_audience_id: str,
    user_token: str,
    schema: list[str],
    data_rows: list[list[str]],
    action: str = 'add',
) -> dict:
    """Add or remove SHA-256 hashed customer rows on a Meta Custom Audience."""
    import json

    method = 'DELETE' if action == 'remove' else 'POST'
    payload = {'schema': schema, 'data': data_rows}
    return _graph_request(
        method,
        f'/{meta_audience_id}/users',
        data={
            'payload': json.dumps(payload),
            'access_token': user_token,
        },
    )


def upload_ad_image(ad_account_id: str, user_token: str, file_bytes: bytes, filename: str) -> str:
    """Upload a validated image binary to Meta Ad Account and return its image hash."""
    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    resp = _graph_request(
        'POST',
        f'/{acct}/adimages',
        data={'access_token': user_token},
        files={'filename': (filename or 'creative.jpg', file_bytes)},
    )
    images = resp.get('images') or {}
    for _name, info in images.items():
        if isinstance(info, dict) and info.get('hash'):
            return str(info['hash'])
    raise MetaAPIError('Meta did not return an image hash for the uploaded creative.')


def create_lead_form(
    page_id: str,
    page_token: str,
    name: str,
    questions: list[dict],
    privacy_url: str = 'https://cenvora.co.in/privacy',
) -> dict:
    """Create an Instant Lead Form directly on a Facebook Page."""
    import json

    return _graph_request(
        'POST',
        f'/{page_id}/leadgen_forms',
        data={
            'name': name[:100],
            'questions': json.dumps(questions),
            'privacy_policy': json.dumps({'url': privacy_url, 'link_text': 'Privacy Policy'}),
            'follow_up_action_url': privacy_url,
            'access_token': page_token,
        },
    )


def create_ad_campaign(
    ad_account_id: str,
    user_token: str,
    name: str,
    objective: str = 'OUTCOME_LEADS',
    status: str = 'PAUSED',
    special_ad_categories: list[str] | None = None,
    daily_budget_paise: int | None = None,
) -> dict:
    import json

    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    data = {
        'name': name[:200],
        'objective': objective,
        'status': status,
        'special_ad_categories': json.dumps(special_ad_categories or []),
        'access_token': user_token,
    }
    if daily_budget_paise is not None:
        data['daily_budget'] = str(int(daily_budget_paise))
        data['bid_strategy'] = 'LOWEST_COST_WITHOUT_CAP'
    else:
        data['is_adset_budget_sharing_enabled'] = 'false'
    return _graph_request('POST', f'/{acct}/campaigns', data=data)


def create_ad_set(
    ad_account_id: str,
    user_token: str,
    campaign_id: str,
    name: str,
    daily_budget_paise: int | None,
    targeting: dict,
    optimization_goal: str = 'LEAD_GENERATION',
    billing_event: str = 'IMPRESSIONS',
    page_id: str | None = None,
    pixel_id: str | None = None,
    custom_event_type: str | None = None,
    bid_amount_paise: int | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    status: str = 'PAUSED',
) -> dict:
    import json

    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    safe_targeting = dict(targeting or {})
    safe_targeting.setdefault('targeting_automation', {'advantage_audience': 0})
    data = {
        'name': name[:200],
        'campaign_id': campaign_id,
        'billing_event': billing_event,
        'optimization_goal': optimization_goal,
        'targeting': json.dumps(safe_targeting),
        'status': status,
        'access_token': user_token,
    }
    if daily_budget_paise is not None:
        data['daily_budget'] = str(int(daily_budget_paise))
    if bid_amount_paise:
        data['bid_strategy'] = 'COST_CAP'
        data['bid_amount'] = str(int(bid_amount_paise))
    else:
        data['bid_strategy'] = 'LOWEST_COST_WITHOUT_CAP'

    if optimization_goal == 'LINK_CLICKS':
        data['destination_type'] = 'WEBSITE'
    elif optimization_goal == 'LEAD_GENERATION':
        data['destination_type'] = 'ON_AD'
    if pixel_id and custom_event_type:
        data['promoted_object'] = json.dumps({
            'pixel_id': pixel_id,
            'custom_event_type': custom_event_type,
        })
    elif page_id and optimization_goal == 'LEAD_GENERATION':
        data['promoted_object'] = json.dumps({'page_id': page_id})
    if start_time:
        data['start_time'] = start_time
    if end_time:
        data['end_time'] = end_time
    return _graph_request('POST', f'/{acct}/adsets', data=data)


def create_ad_creative(
    ad_account_id: str,
    user_token: str,
    page_id: str,
    name: str,
    message: str,
    headline: str,
    cta_type: str = 'GET_QUOTE',
    image_hash: str = '',
    video_id: str = '',
    carousel_cards: list[dict] | None = None,
    link_url: str = 'https://cenvora.co.in',
    lead_form_id: str = '',
) -> dict:
    import json

    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    cta_obj = {'type': cta_type}
    if lead_form_id:
        cta_obj['value'] = {'lead_gen_form_id': lead_form_id}

    if carousel_cards and len(carousel_cards) >= 2:
        attachments = []
        for card in carousel_cards[:5]:
            att = {
                'link': card.get('link') or link_url or 'https://cenvora.co.in',
                'name': (card.get('headline') or headline)[:200],
                'description': (card.get('description') or '')[:200],
                'call_to_action': cta_obj,
            }
            if card.get('image_hash'):
                att['image_hash'] = card['image_hash']
            attachments.append(att)
        story_spec = {
            'page_id': page_id,
            'link_data': {
                'message': message,
                'link': link_url or 'https://cenvora.co.in',
                'child_attachments': attachments,
            },
        }
    elif video_id:
        video_data = {
            'video_id': video_id,
            'message': message,
            'title': headline[:200],
            'call_to_action': cta_obj,
        }
        if image_hash:
            video_data['image_hash'] = image_hash
        story_spec = {
            'page_id': page_id,
            'video_data': video_data,
        }
    else:
        link_data = {
            'message': message,
            'name': headline[:200],
            'link': link_url or 'https://cenvora.co.in',
            'call_to_action': cta_obj,
        }
        if image_hash:
            link_data['image_hash'] = image_hash
        story_spec = {
            'page_id': page_id,
            'link_data': link_data,
        }
    return _graph_request(
        'POST',
        f'/{acct}/adcreatives',
        data={
            'name': name[:200],
            'object_story_spec': json.dumps(story_spec),
            'access_token': user_token,
        },
    )


def create_ad(
    ad_account_id: str,
    user_token: str,
    adset_id: str,
    creative_id: str,
    name: str,
    status: str = 'PAUSED',
) -> dict:
    import json

    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    return _graph_request(
        'POST',
        f'/{acct}/ads',
        data={
            'name': name[:200],
            'adset_id': adset_id,
            'creative': json.dumps({'creative_id': creative_id}),
            'status': status,
            'access_token': user_token,
        },
    )


def update_campaign_or_adset(
    object_id: str,
    user_token: str,
    status: str | None = None,
    daily_budget_paise: int | None = None,
) -> dict:
    data = {'access_token': user_token}
    if status:
        data['status'] = status
    if daily_budget_paise is not None:
        data['daily_budget'] = str(int(daily_budget_paise))
    return _graph_request('POST', f'/{object_id}', data=data)


def delete_meta_object(object_id: str, user_token: str) -> dict:
    """Best-effort cleanup helper for compensating rollback."""
    return _graph_request('DELETE', f'/{object_id}', params={'access_token': user_token})


def get_ad_account_health(ad_account_id: str, user_token: str) -> dict:
    """Check Meta Ad Account billing & status (1=Active, 2=Disabled, 3=Unsettled)."""
    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    return _graph_request(
        'GET',
        f'/{acct}',
        params={
            'fields': 'account_status,disable_reason,funding_source_details',
            'access_token': user_token,
        },
    )


def create_lookalike_audience(
    ad_account_id: str,
    user_token: str,
    origin_audience_id: str,
    name: str,
    country: str = 'IN',
    ratio: float = 0.01,
) -> dict:
    import json

    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    return _graph_request(
        'POST',
        f'/{acct}/customaudiences',
        data={
            'name': name[:100],
            'subtype': 'LOOKALIKE',
            'origin_audience_id': origin_audience_id,
            'lookalike_spec': json.dumps({
                'type': 'similarity',
                'country': country.upper()[:2],
                'ratio': float(ratio),
            }),
            'access_token': user_token,
        },
    )


def fetch_ad_level_insights(
    ad_account_id: str,
    user_token: str,
    campaign_id: str,
    since: str,
    until: str,
) -> list[dict]:
    import json

    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    data = _graph_request(
        'GET',
        f'/{acct}/insights',
        params={
            'level': 'ad',
            'filtering': json.dumps([
                {'field': 'campaign.id', 'operator': 'EQUAL', 'value': str(campaign_id)}
            ]),
            'time_range': json.dumps({'since': since, 'until': until}),
            'fields': 'ad_id,ad_name,spend,impressions,clicks,actions',
            'limit': 100,
            'access_token': user_token,
        },
    )
    return data.get('data') or []


def search_targeting(user_token: str, search_type: str, query: str) -> list[dict]:
    """Search Meta cities/states (adgeolocation) or interests (adinterest)."""
    stype = 'adinterest' if search_type == 'interest' else 'adgeolocation'
    params = {'type': stype, 'q': query, 'limit': 15, 'access_token': user_token}
    if stype == 'adgeolocation':
        params['location_types'] = '["city","region","country"]'
    data = _graph_request('GET', '/search', params=params)
    return data.get('data') or []


def upload_ad_video(ad_account_id: str, user_token: str, file_bytes: bytes, filename: str) -> str:
    """Upload an MP4/MOV video binary to Meta Ad Account and return its video ID."""
    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    resp = _graph_request(
        'POST',
        f'/{acct}/advideos',
        data={'title': (filename or 'ad_video.mp4')[:150], 'access_token': user_token},
        files={'source': (filename or 'ad_video.mp4', file_bytes)},
    )
    vid = str(resp.get('id') or '')
    if not vid:
        raise MetaAPIError('Meta did not return a video ID for the uploaded video.')
    return vid


def fetch_ad_sets(ad_account_id: str, user_token: str) -> list[dict]:
    """Fetch Ad Sets for the 3-tab Ads Manager Grid."""
    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    data = _graph_request(
        'GET',
        f'/{acct}/adsets',
        params={
            'fields': 'id,name,campaign_id,status,effective_status,daily_budget,optimization_goal,start_time,end_time',
            'limit': 100,
            'access_token': user_token,
        },
    )
    return data.get('data') or []


def fetch_ads(ad_account_id: str, user_token: str) -> list[dict]:
    """Fetch Ads for the 3-tab Ads Manager Grid."""
    acct = ad_account_id if ad_account_id.startswith('act_') else f'act_{ad_account_id}'
    data = _graph_request(
        'GET',
        f'/{acct}/ads',
        params={
            'fields': 'id,name,adset_id,campaign_id,status,effective_status,creative{id,title,body,thumbnail_url}',
            'limit': 100,
            'access_token': user_token,
        },
    )
    return data.get('data') or []

