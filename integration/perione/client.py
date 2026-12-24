"""Low-level HTTP client for PeriOne E-Way Bill (v1.03) and e-Invoice (V1_03) APIs."""
import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Any, Optional

import requests
from django.conf import settings
from django.core.cache import cache

from .error_codes import map_nic_errors
from .resilience import (
    CircuitBreakerOpenError,
    ServiceCircuitBreaker,
    backoff_with_jitter,
    scrub_secrets,
    singleflight_lock,
)

logger = logging.getLogger(__name__)


class PeriOneAPIError(Exception):
    """Structured error raised on PeriOne API failure."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        errors: Optional[list[dict[str, str]]] = None,
        raw: Any = None,
        retry_after: Optional[int] = None,
        is_timeout: bool = False,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code or 502
        self.errors = errors or [{'code': 'PERIONE_ERROR', 'field': '', 'message': message}]
        self.raw = scrub_secrets(raw) if raw is not None else None
        self.retry_after = retry_after
        self.is_timeout = is_timeout


class PeriOneConfigError(PeriOneAPIError):
    """Raised when required PERIONE_* environment variables or tenant credentials are missing."""

    def __init__(self, message: str):
        super().__init__(
            message,
            status_code=503,
            errors=[{'code': 'PERIONE_NOT_CONFIGURED', 'field': '', 'message': message}],
        )


@dataclass(frozen=True)
class PeriOneCredentials:
    service: str  # 'eway' | 'einvoice'
    mode: str     # 'sandbox' | 'live'
    base_url: str
    email: str
    client_id: str
    client_secret: str
    username: str
    password: str
    gstin: str
    ip_address: str = '0.0.0.0'

    @property
    def missing_fields(self) -> list[str]:
        required = {
            'base_url': self.base_url,
            'email': self.email,
            'client_id': self.client_id,
            'client_secret': self.client_secret,
            'username': self.username,
            'password': self.password,
            'gstin': self.gstin,
        }
        return [name for name, val in required.items() if not str(val or '').strip()]

    @property
    def is_configured(self) -> bool:
        return not self.missing_fields

    @property
    def _fingerprint(self) -> str:
        return hashlib.sha256(
            f'{self.service}:{self.mode}:{self.base_url}:{self.client_id}:{self.gstin}:{self.username}'.encode('utf-8')
        ).hexdigest()[:20]

    @property
    def token_cache_key(self) -> str:
        return f'perione:auth_token:{self._fingerprint}'

    @property
    def token_lock_key(self) -> str:
        return f'perione:token_lock:{self._fingerprint}'


class PeriOneClient:
    """
    Production HTTP client for PeriOne:
    - Split connect/read timeouts
    - Per-service Redis Circuit Breaker (bulkhead isolation)
    - Singleflight lock on /authenticate token refresh
    - Exponential backoff + jitter on safe GET requests ONLY
    - Never blindly retries mutating POST calls on read timeout
    """

    def __init__(self, creds: PeriOneCredentials, request_id: str = ''):
        if not creds.is_configured:
            raise PeriOneConfigError(
                f'PeriOne {creds.service} credentials missing: {", ".join(creds.missing_fields)}.'
            )
        self.creds = creds
        self.request_id = request_id
        self.timeout = (
            float(getattr(settings, 'PERIONE_CONNECT_TIMEOUT', 3.0)),
            float(getattr(settings, 'PERIONE_READ_TIMEOUT', 12.0)),
        )
        self.token_ttl = int(getattr(settings, 'PERIONE_TOKEN_CACHE_TTL', 3300))
        self.breaker = ServiceCircuitBreaker(creds.service)

    def _base_headers(self, include_auth_token: bool = False) -> dict[str, str]:
        headers = {
            'ip_address': self.creds.ip_address,
            'client_id': self.creds.client_id,
            'client_secret': self.creds.client_secret,
            'gstin': self.creds.gstin,
            'Accept': 'application/json',
            'Content-Type': 'application/json',
        }
        if self.request_id:
            headers['X-Request-Id'] = self.request_id
        if self.creds.service == 'einvoice':
            headers['username'] = self.creds.username
        if include_auth_token:
            token = self.get_auth_token()
            if token:
                headers['auth-token'] = token
        return headers

    def get_auth_token(self, force_refresh: bool = False) -> str:
        if not force_refresh:
            cached = cache.get(self.creds.token_cache_key)
            if cached:
                return cached

        with singleflight_lock(self.creds.token_lock_key, ttl_seconds=10, wait_timeout=3.0):
            if not force_refresh:
                cached = cache.get(self.creds.token_cache_key)
                if cached:
                    return cached

            if self.creds.service == 'eway':
                url = f'{self.creds.base_url.rstrip("/")}/ewaybillapi/v1.03/authenticate'
                params = {
                    'email': self.creds.email,
                    'username': self.creds.username,
                    'password': self.creds.password,
                }
                headers = {
                    'ip_address': self.creds.ip_address,
                    'client_id': self.creds.client_id,
                    'client_secret': self.creds.client_secret,
                    'gstin': self.creds.gstin,
                    'Accept': 'application/json',
                }
            else:
                url = f'{self.creds.base_url.rstrip("/")}/einvoice/authenticate'
                params = {'email': self.creds.email}
                headers = {
                    'username': self.creds.username,
                    'password': self.creds.password,
                    'ip_address': self.creds.ip_address,
                    'client_id': self.creds.client_id,
                    'client_secret': self.creds.client_secret,
                    'gstin': self.creds.gstin,
                    'Accept': 'application/json',
                }

            resp = self._do_request('GET', url, headers=headers, params=params, safe_retry=True)
            data = self._parse_json(resp)
            token = (
                data.get('authToken')
                or data.get('AuthToken')
                or (data.get('data') or {}).get('AuthToken')
                or (data.get('Data') or {}).get('AuthToken')
                or ''
            )
            if not token:
                raise PeriOneAPIError(
                    f'PeriOne {self.creds.service} authentication succeeded but returned no auth token.',
                    status_code=502,
                    errors=[{'code': 'EMPTY_AUTH_TOKEN', 'field': 'auth_token', 'message': 'Authentication response did not include an auth token.'}],
                    raw=data,
                )
            cache.set(self.creds.token_cache_key, token, timeout=self.token_ttl)
            return token

    def _do_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        safe_retry: bool = False,
    ) -> requests.Response:
        try:
            self.breaker.before_call()
        except CircuitBreakerOpenError as exc:
            raise PeriOneAPIError(
                str(exc),
                status_code=503,
                errors=[{'code': 'CIRCUIT_OPEN', 'field': '', 'message': str(exc)}],
                retry_after=exc.retry_after,
            ) from exc

        attempts = 3 if safe_retry else 1
        last_exc = None
        for attempt in range(attempts):
            try:
                resp = requests.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=self.timeout,
                )
                if resp.status_code >= 500:
                    self.breaker.record_failure()
                    if safe_retry and attempt + 1 < attempts:
                        time.sleep(backoff_with_jitter(attempt))
                        continue
                else:
                    self.breaker.record_success()
                return resp
            except requests.Timeout as exc:
                self.breaker.record_failure()
                last_exc = exc
                if safe_retry and attempt + 1 < attempts:
                    time.sleep(backoff_with_jitter(attempt))
                    continue
                raise PeriOneAPIError(
                    'PeriOne timed out while waiting for a response.',
                    status_code=504,
                    errors=[{'code': 'GATEWAY_TIMEOUT', 'field': '', 'message': 'Downstream NIC/PeriOne timed out. Verify document status before retrying.'}],
                    is_timeout=True,
                ) from exc
            except requests.RequestException as exc:
                self.breaker.record_failure()
                last_exc = exc
                if safe_retry and attempt + 1 < attempts:
                    time.sleep(backoff_with_jitter(attempt))
                    continue
                raise PeriOneAPIError(
                    'Could not reach PeriOne API.',
                    status_code=502,
                    errors=[{'code': 'NETWORK_ERROR', 'field': '', 'message': str(exc)}],
                ) from exc

        raise PeriOneAPIError(f'PeriOne request failed: {last_exc}', status_code=502)

    @staticmethod
    def _parse_json(resp: requests.Response) -> dict[str, Any]:
        try:
            data = resp.json()
        except ValueError:
            data = {'raw': resp.text[:500]}

        if resp.status_code >= 400:
            mapped = map_nic_errors(data, default_message=f'PeriOne returned HTTP {resp.status_code}.')
            raise PeriOneAPIError(
                mapped[0]['message'],
                status_code=resp.status_code,
                errors=mapped,
                raw=data,
            )

        if not isinstance(data, dict):
            return {'data': data}

        # NIC often returns HTTP 200 with status_cd='0' or Status=0 on business rejection
        status_cd = data.get('status_cd')
        status_flag = data.get('Status')
        if str(status_cd) == '0' or status_flag == 0:
            mapped = map_nic_errors(data, default_message='Rejected by NIC/PeriOne.')
            raise PeriOneAPIError(mapped[0]['message'], status_code=422, errors=mapped, raw=data)

        return data

    @staticmethod
    def _is_expired_token_error(exc: PeriOneAPIError) -> bool:
        return any(e.get('code') in ('NIC_238', 'NIC_105') for e in (exc.errors or []))

    def request_eway(
        self,
        method: str,
        endpoint: str,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> tuple[dict[str, Any], int]:
        url = f'{self.creds.base_url.rstrip("/")}/ewaybillapi/v1.03/ewayapi/{endpoint.lstrip("/")}'
        query = {'email': self.creds.email, **(params or {})}
        headers = self._base_headers(include_auth_token=True)
        resp = self._do_request(
            method, url, headers=headers, params=query, json_body=json_body, safe_retry=(method == 'GET')
        )
        try:
            return self._parse_json(resp), resp.status_code
        except PeriOneAPIError as exc:
            if not self._is_expired_token_error(exc):
                raise
            # Refresh expired NIC auth token once and retry
            headers['auth-token'] = self.get_auth_token(force_refresh=True)
            resp = self._do_request(
                method, url, headers=headers, params=query, json_body=json_body, safe_retry=(method == 'GET')
            )
            return self._parse_json(resp), resp.status_code

    def request_einvoice(
        self,
        method: str,
        action_type: str,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> tuple[dict[str, Any], int]:
        url = f'{self.creds.base_url.rstrip("/")}/einvoice/type/{action_type}/version/V1_03'
        query = {'email': self.creds.email, **(params or {})}
        headers = self._base_headers(include_auth_token=True)
        resp = self._do_request(
            method, url, headers=headers, params=query, json_body=json_body, safe_retry=(method == 'GET')
        )
        try:
            return self._parse_json(resp), resp.status_code
        except PeriOneAPIError as exc:
            if not self._is_expired_token_error(exc):
                raise
            headers['auth-token'] = self.get_auth_token(force_refresh=True)
            resp = self._do_request(
                method, url, headers=headers, params=query, json_body=json_body, safe_retry=(method == 'GET')
            )
            return self._parse_json(resp), resp.status_code
