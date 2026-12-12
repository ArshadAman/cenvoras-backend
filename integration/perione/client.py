"""Low-level HTTP client for PeriOne E-Way Bill (v1.03) and e-Invoice (V1_03) APIs."""
import hashlib
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)


class PeriOneAPIError(Exception):
    """Structured error raised on PeriOne API failure."""

    def __init__(self, message: str, status_code: Optional[int] = None, error_codes: Any = None, raw: Any = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_codes = error_codes
        self.raw = raw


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
    def is_configured(self) -> bool:
        return bool(self.email and self.client_id and self.client_secret and self.username and self.password and self.gstin)

    @property
    def token_cache_key(self) -> str:
        fingerprint = hashlib.sha256(
            f'{self.service}:{self.mode}:{self.client_id}:{self.gstin}:{self.username}'.encode('utf-8')
        ).hexdigest()[:20]
        return f'perione:auth_token:{fingerprint}'


class PeriOneClient:
    """Timeout-bounded, token-cached HTTP client for PeriOne APIs."""

    def __init__(self, creds: PeriOneCredentials, timeout: Optional[int] = None):
        self.creds = creds
        self.timeout = timeout or getattr(settings, 'PERIONE_REQUEST_TIMEOUT', 15)
        self.token_ttl = getattr(settings, 'PERIONE_TOKEN_CACHE_TTL', 3300)

    def _base_headers(self, include_auth_token: bool = False) -> dict[str, str]:
        headers = {
            'ip_address': self.creds.ip_address,
            'client_id': self.creds.client_id,
            'client_secret': self.creds.client_secret,
            'gstin': self.creds.gstin,
            'Accept': 'application/json',
            'Content-Type': 'application/json',
        }
        if self.creds.service == 'einvoice':
            headers['username'] = self.creds.username
        if include_auth_token:
            token = self.get_auth_token()
            if token:
                headers['auth-token'] = token
        return headers

    def get_auth_token(self, force_refresh: bool = False) -> str:
        if not self.creds.is_configured:
            return ''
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
        if token:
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
        attempts = 2 if safe_retry else 1
        last_exc = None
        for attempt in range(attempts):
            try:
                resp = requests.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=(min(5, self.timeout), self.timeout),
                )
                if resp.status_code >= 500 and safe_retry and attempt + 1 < attempts:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                return resp
            except requests.RequestException as exc:
                last_exc = exc
                if safe_retry and attempt + 1 < attempts:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                raise PeriOneAPIError(f'PeriOne network error: {exc}', status_code=502) from exc
        raise PeriOneAPIError(f'PeriOne request failed: {last_exc}', status_code=502)

    @staticmethod
    def _parse_json(resp: requests.Response) -> dict[str, Any]:
        try:
            data = resp.json()
        except ValueError:
            data = {'raw': resp.text[:500]}
        if resp.status_code >= 400:
            msg = (
                (data.get('error') or {}).get('message')
                if isinstance(data.get('error'), dict)
                else data.get('message') or data.get('status_desc') or f'HTTP {resp.status_code}'
            )
            raise PeriOneAPIError(str(msg), status_code=resp.status_code, raw=data)
        return data if isinstance(data, dict) else {'data': data}

    def request_eway(
        self,
        method: str,
        endpoint: str,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> tuple[dict[str, Any], int]:
        url = f'{self.creds.base_url.rstrip("/")}/ewaybillapi/v1.03/ewayapi/{endpoint.lstrip("/")}'
        query = {'email': self.creds.email, **(params or {})}
        headers = self._base_headers(include_auth_token=False)
        resp = self._do_request(method, url, headers=headers, params=query, json_body=json_body, safe_retry=(method == 'GET'))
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
        resp = self._do_request(method, url, headers=headers, params=query, json_body=json_body, safe_retry=(method == 'GET'))
        return self._parse_json(resp), resp.status_code


# ─── Simulated Sandbox Payloads (dev/test fallback when env vars unset) ─────

def simulated_generate_eway_bill(payload: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now()
    distance = int(payload.get('transDistance') or 100)
    valid_days = max(1, (distance + 199) // 200)
    seed = f'{payload.get("docNo", "")}:{now.strftime("%Y%m%d%H%M%S")}'
    ewb_no = str(100000000000 + int(hashlib.sha256(seed.encode()).hexdigest()[:10], 16) % 899999999999)
    return {
        'status_cd': '1',
        'ewayBillNo': ewb_no,
        'ewayBillDate': now.strftime('%d/%m/%Y %I:%M:%S %p'),
        'validUpto': (now + timedelta(days=valid_days)).strftime('%d/%m/%Y %I:%M:%S %p'),
        'alert': 'SANDBOX DEMO — NOT VALID FOR TRANSIT',
        'is_simulated': True,
    }


def simulated_update_part_b(payload: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now()
    return {
        'status_cd': '1',
        'ewbNo': payload.get('ewbNo'),
        'vehUpdDate': now.strftime('%d/%m/%Y %I:%M:%S %p'),
        'validUpto': (now + timedelta(days=1)).strftime('%d/%m/%Y %I:%M:%S %p'),
        'is_simulated': True,
    }


def simulated_cancel_eway_bill(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        'status_cd': '1',
        'ewayBillNo': payload.get('ewbNo'),
        'cancelDate': datetime.now().strftime('%d/%m/%Y %I:%M:%S %p'),
        'is_simulated': True,
    }


def simulated_extend_validity(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        'status_cd': '1',
        'ewbNo': payload.get('ewbNo'),
        'validUpto': (datetime.now() + timedelta(days=2)).strftime('%d/%m/%Y %I:%M:%S %p'),
        'is_simulated': True,
    }


def simulated_generate_einvoice(payload: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now()
    irn = hashlib.sha256(f'{payload.get("DocDtls", {}).get("No", "")}:{uuid.uuid4()}'.encode()).hexdigest()
    ack_no = str(112200000000000 + int(irn[:8], 16) % 99999999)
    return {
        'status_cd': '1',
        'data': {
            'AckNo': ack_no,
            'AckDt': now.strftime('%Y-%m-%d %H:%M:%S'),
            'Irn': irn,
            'SignedInvoice': payload,
            'SignedQRCode': f'DEMO-QR:{irn[:32]}',
            'Status': 'ACT',
        },
        'is_simulated': True,
    }


def simulated_gstin_details(gstin: str) -> dict[str, Any]:
    state_code = gstin[:2] if len(gstin) >= 2 else '29'
    return {
        'status_cd': '1',
        'gstin': gstin,
        'tradeName': f'Sandbox Demo Enterprise ({state_code})',
        'legalName': f'Sandbox Demo Enterprise Pvt Ltd',
        'status': 'Active',
        'txpType': 'REG',
        'stateCode': state_code,
        'addrBnm': 'MG Road Demo Plaza',
        'addrSt': 'Main Street',
        'addrLoc': 'Bengaluru' if state_code == '29' else 'Demo City',
        'addrPncd': 560001 if state_code == '29' else 110001,
        'is_simulated': True,
    }


def simulated_hsn_details(hsn_code: str) -> dict[str, Any]:
    return {
        'status_cd': '1',
        'hsnCode': str(hsn_code),
        'desc': f'Demo Goods Description (HSN {hsn_code})',
        'is_simulated': True,
    }
