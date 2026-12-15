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


def build_oauth_url(state: str, redirect_uri: str | None = None) -> str:
    """Build the Meta OAuth dialog URL with least-privilege CRM scopes."""
    cfg = get_meta_config()
    params = {
        'client_id': cfg['app_id'],
        'redirect_uri': redirect_uri or cfg['redirect_uri'],
        'state': state,
        'scope': ','.join(META_OAUTH_SCOPES),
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


def _graph_request(method: str, path: str, *, params: dict | None = None, data: dict | None = None) -> dict:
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
        raise MetaAPIError(
            err.get('message') or f'Meta Graph API error ({resp.status_code}).',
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
