"""High-level PeriOne gateway resolving unified env config / BYOK, quota reservation & usage logs."""
import time
from datetime import datetime
from typing import Any, Callable, Optional

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F

from .client import PeriOneAPIError, PeriOneClient, PeriOneConfigError, PeriOneCredentials
from .models import PeriOneUsageLog, TenantPeriOneConfig
from .resilience import scrub_secrets


class PeriOneQuotaExceededError(PeriOneAPIError):
    """Raised when a tenant exhausts its monthly PeriOne credit quota."""


class PeriOneGateway:
    """
    Single entry point for all PeriOne E-Way Bill, e-Invoice, and GST lookups.
    Uses ONE unified PERIONE_* env set (swap .env values only when moving Sandbox -> Live).
    """

    def __init__(self, tenant, request_id: str = ''):
        self.tenant = tenant
        self.request_id = request_id

    @staticmethod
    def platform_mode() -> str:
        mode = str(getattr(settings, 'PERIONE_MODE', 'sandbox') or 'sandbox').strip().lower()
        return 'live' if mode == 'live' else 'sandbox'

    def get_or_create_config(self) -> TenantPeriOneConfig:
        config, _ = TenantPeriOneConfig.objects.get_or_create(
            tenant=self.tenant,
            defaults={
                'mode': self.platform_mode(),
                'gstin': getattr(self.tenant, 'gstin', '') or '',
            },
        )
        return config

    def resolve_credentials(self, service: str, config: Optional[TenantPeriOneConfig] = None) -> PeriOneCredentials:
        cfg = config or self.get_or_create_config()
        # PERIONE_MODE in .env is authoritative so switching Sandbox -> Live requires zero DB/code changes.
        mode = self.platform_mode()
        base_url = getattr(settings, 'PERIONE_BASE_URL', 'https://staging.perione.in')

        if service == 'eway' and cfg.has_byok_eway:
            cid, csec = cfg.get_byok_eway_credentials()
            email = cfg.byok_email or getattr(settings, 'PERIONE_EMAIL', '')
        elif service == 'einvoice' and cfg.has_byok_einv:
            cid, csec = cfg.get_byok_einv_credentials()
            email = cfg.byok_email or getattr(settings, 'PERIONE_EMAIL', '')
        elif service == 'eway':
            cid = getattr(settings, 'PERIONE_EWAY_CLIENT_ID', '')
            csec = getattr(settings, 'PERIONE_EWAY_CLIENT_SECRET', '')
            email = getattr(settings, 'PERIONE_EMAIL', '')
        else:
            cid = getattr(settings, 'PERIONE_EINV_CLIENT_ID', '')
            csec = getattr(settings, 'PERIONE_EINV_CLIENT_SECRET', '')
            email = getattr(settings, 'PERIONE_EMAIL', '')

        # In live mode, prefer tenant's own connected NIC API user credentials; in sandbox, use platform defaults
        if mode == 'live' and cfg.has_live_nic_auth:
            username = cfg.nic_username
            password = cfg.get_nic_password()
            gstin = cfg.gstin or getattr(self.tenant, 'gstin', '') or ''
        else:
            username = getattr(settings, 'PERIONE_DEFAULT_USERNAME', '') or cfg.nic_username
            password = getattr(settings, 'PERIONE_DEFAULT_PASSWORD', '') or cfg.get_nic_password()
            gstin = getattr(settings, 'PERIONE_DEFAULT_GSTIN', '') or cfg.gstin or getattr(self.tenant, 'gstin', '') or ''

        return PeriOneCredentials(
            service=service,
            mode=mode,
            base_url=base_url,
            email=email,
            client_id=cid,
            client_secret=csec,
            username=username,
            password=password,
            gstin=gstin,
            ip_address=getattr(settings, 'PERIONE_IP_ADDRESS', '0.0.0.0'),
        )

    def reserve_credit(self, config: TenantPeriOneConfig, is_demo: bool) -> bool:
        """Short atomic TX reserving 1 credit BEFORE making any external HTTP call."""
        if is_demo:
            return False
        current_month = datetime.now().strftime('%Y-%m')
        with transaction.atomic():
            locked = TenantPeriOneConfig.objects.select_for_update().get(pk=config.pk)
            if locked.quota_reset_month != current_month:
                locked.used_credits = 0
                locked.quota_reset_month = current_month
                locked.save(update_fields=['used_credits', 'quota_reset_month', 'updated_at'])
            if locked.used_credits >= locked.monthly_quota:
                raise PeriOneQuotaExceededError(
                    'Monthly compliance API quota exceeded. Upgrade plan or configure BYOK.',
                    status_code=429,
                )
            TenantPeriOneConfig.objects.filter(pk=locked.pk).update(used_credits=F('used_credits') + 1)
        return True

    def refund_credit(self, config: TenantPeriOneConfig, reserved: bool) -> None:
        if not reserved:
            return
        TenantPeriOneConfig.objects.filter(pk=config.pk, used_credits__gt=0).update(
            used_credits=F('used_credits') - 1
        )

    def _execute(
        self,
        service: str,
        action: str,
        fn: Callable[[PeriOneClient], tuple[dict[str, Any], int]],
        *,
        idempotency_key: str = '',
        reference_model: str = '',
        reference_id: str = '',
        consume_credit: bool = False,
        config: Optional[TenantPeriOneConfig] = None,
    ) -> dict[str, Any]:
        cfg = config or self.get_or_create_config()
        is_demo = cfg.mode != 'live'
        creds = self.resolve_credentials(service, cfg)
        if not creds.is_configured:
            raise PeriOneConfigError(
                f'PeriOne {service} is not configured. Set {", ".join(creds.missing_fields)} in .env.'
            )

        reserved = self.reserve_credit(cfg, is_demo=is_demo) if consume_credit else False
        started = time.monotonic()
        client = PeriOneClient(creds, request_id=self.request_id)
        try:
            data, http_status = fn(client)
            latency_ms = int((time.monotonic() - started) * 1000)
            PeriOneUsageLog.objects.create(
                tenant=self.tenant,
                service=service,
                action=action,
                status='success',
                is_demo=is_demo,
                http_status=http_status,
                latency_ms=latency_ms,
                idempotency_key=idempotency_key,
                reference_model=reference_model,
                reference_id=str(reference_id) if reference_id else '',
            )
            return {**scrub_secrets(data), '_meta': {'mode': cfg.mode, 'is_demo': is_demo}}
        except PeriOneAPIError as exc:
            if not exc.is_timeout:
                self.refund_credit(cfg, reserved)
            latency_ms = int((time.monotonic() - started) * 1000)
            PeriOneUsageLog.objects.create(
                tenant=self.tenant,
                service=service,
                action=action,
                status='error',
                is_demo=is_demo,
                http_status=exc.status_code,
                latency_ms=latency_ms,
                idempotency_key=idempotency_key,
                reference_model=reference_model,
                reference_id=str(reference_id) if reference_id else '',
                error_message=str(exc.message)[:1000],
            )
            raise

    def test_connection(self) -> dict[str, Any]:
        """Verify live PeriOne authentication for both E-Way Bill and e-Invoice credentials."""
        cfg = self.get_or_create_config()
        results: dict[str, Any] = {'mode': cfg.mode, 'base_url': getattr(settings, 'PERIONE_BASE_URL', '')}
        for svc in ('eway', 'einvoice'):
            started = time.monotonic()
            try:
                creds = self.resolve_credentials(svc, cfg)
                client = PeriOneClient(creds, request_id=self.request_id)
                token = client.get_auth_token(force_refresh=True)
                results[svc] = {
                    'ok': bool(token),
                    'latency_ms': int((time.monotonic() - started) * 1000),
                    'gstin': creds.gstin,
                }
            except PeriOneAPIError as exc:
                results[svc] = {
                    'ok': False,
                    'latency_ms': int((time.monotonic() - started) * 1000),
                    'error': exc.message,
                }
        return results

    # ─── E-Way Bill Core v1 ─────────────────────────────────────────────────

    def generate_eway_bill(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute('eway', 'genewaybill', lambda c: c.request_eway('POST', 'genewaybill', json_body=payload), **meta)

    def update_part_b(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute('eway', 'vehewb', lambda c: c.request_eway('POST', 'vehewb', json_body=payload), **meta)

    def cancel_eway_bill(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute('eway', 'canewb', lambda c: c.request_eway('POST', 'canewb', json_body=payload), **meta)

    def extend_eway_validity(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute('eway', 'extendvalidity', lambda c: c.request_eway('POST', 'extendvalidity', json_body=payload), **meta)

    def get_eway_bill_details(self, ewb_no: str, **meta) -> dict[str, Any]:
        return self._execute('eway', 'getewaybill', lambda c: c.request_eway('GET', 'getewaybill', params={'ewbNo': ewb_no}), **meta)

    def get_eway_bill_by_consigner_doc(self, doc_type: str, doc_no: str, **meta) -> dict[str, Any]:
        return self._execute(
            'eway',
            'getewaybillgeneratedbyconsigner',
            lambda c: c.request_eway('GET', 'getewaybillgeneratedbyconsigner', params={'docType': doc_type, 'docNo': doc_no}),
            **meta,
        )

    def get_error_list(self) -> dict[str, Any]:
        cache_key = 'perione:eway:error_list'
        cached = cache.get(cache_key)
        if cached:
            return cached
        res = self._execute('eway', 'geterrorlist', lambda c: c.request_eway('GET', 'geterrorlist'))
        cache.set(cache_key, res, timeout=86400)
        return res

    # ─── GSTIN & HSN Lookups (cached) ───────────────────────────────────────

    def get_gstin_details(self, gstin: str) -> dict[str, Any]:
        normalized = (gstin or '').strip().upper()
        cache_key = f'perione:gstin:{normalized}'
        cached = cache.get(cache_key)
        if cached:
            return cached
        res = self._execute(
            'eway',
            'getgstindetails',
            lambda c: c.request_eway('GET', 'getgstindetails', params={'GSTIN': normalized}),
            reference_model='GSTIN',
            reference_id=normalized,
        )
        cache.set(cache_key, res, timeout=3600)
        return res

    def get_hsn_details(self, hsn_code: str) -> dict[str, Any]:
        normalized = str(hsn_code or '').strip()
        cache_key = f'perione:hsn:{normalized}'
        cached = cache.get(cache_key)
        if cached:
            return cached
        res = self._execute(
            'eway',
            'gethsndetailsbyhsncode',
            lambda c: c.request_eway('GET', 'gethsndetailsbyhsncode', params={'hsncode': normalized}),
            reference_model='HSN',
            reference_id=normalized,
        )
        cache.set(cache_key, res, timeout=86400)
        return res

    # ─── e-Invoice Core v1 ──────────────────────────────────────────────────

    def generate_einvoice(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute('einvoice', 'GENERATE', lambda c: c.request_einvoice('POST', 'GENERATE', json_body=payload), **meta)

    def generate_eway_bill_by_irn(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute('einvoice', 'GENERATE_EWAYBILL', lambda c: c.request_einvoice('POST', 'GENERATE_EWAYBILL', json_body=payload), **meta)

    def get_irn_by_doc_details(self, doc_type: str, doc_no: str, doc_date: str, **meta) -> dict[str, Any]:
        return self._execute(
            'einvoice',
            'GETIRNBYDOCDETAILS',
            lambda c: c.request_einvoice('GET', 'GETIRNBYDOCDETAILS', params={'doctype': doc_type, 'docnum': doc_no, 'docdate': doc_date}),
            **meta,
        )

    def cancel_einvoice(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute('einvoice', 'CANCEL', lambda c: c.request_einvoice('POST', 'CANCEL', json_body=payload), **meta)
