"""High-level PeriOne gateway resolving BYOK vs master keys, sandbox/live mode, quota & usage logs."""
import time
from datetime import datetime
from typing import Any, Callable, Optional

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F

from .client import (
    PeriOneAPIError,
    PeriOneClient,
    PeriOneCredentials,
    simulated_cancel_eway_bill,
    simulated_extend_validity,
    simulated_generate_einvoice,
    simulated_generate_eway_bill,
    simulated_gstin_details,
    simulated_hsn_details,
    simulated_update_part_b,
)
from .models import PeriOneUsageLog, TenantPeriOneConfig


class PeriOneQuotaExceededError(PeriOneAPIError):
    """Raised when a tenant exhausts its monthly PeriOne credit quota."""


class PeriOneGateway:
    """Single entry point for all PeriOne E-Way Bill, e-Invoice, and GST lookups."""

    def __init__(self, tenant):
        self.tenant = tenant

    def get_or_create_config(self) -> TenantPeriOneConfig:
        default_mode = getattr(settings, 'PERIONE_DEFAULT_MODE', 'sandbox')
        config, _ = TenantPeriOneConfig.objects.get_or_create(
            tenant=self.tenant,
            defaults={
                'mode': default_mode if default_mode in ('sandbox', 'live') else 'sandbox',
                'gstin': getattr(self.tenant, 'gstin', '') or '',
            },
        )
        return config

    def resolve_credentials(self, service: str, config: Optional[TenantPeriOneConfig] = None) -> PeriOneCredentials:
        cfg = config or self.get_or_create_config()
        mode = cfg.mode or 'sandbox'

        if mode == 'live':
            base_url = getattr(settings, 'PERIONE_LIVE_BASE_URL', 'https://api.perione.in')
            if service == 'eway' and cfg.has_byok_eway:
                cid, csec = cfg.get_byok_eway_credentials()
                email = cfg.byok_email or getattr(settings, 'PERIONE_LIVE_EMAIL', '')
            elif service == 'einvoice' and cfg.has_byok_einv:
                cid, csec = cfg.get_byok_einv_credentials()
                email = cfg.byok_email or getattr(settings, 'PERIONE_LIVE_EMAIL', '')
            elif service == 'eway':
                cid = getattr(settings, 'PERIONE_EWAY_LIVE_CLIENT_ID', '')
                csec = getattr(settings, 'PERIONE_EWAY_LIVE_CLIENT_SECRET', '')
                email = getattr(settings, 'PERIONE_LIVE_EMAIL', '')
            else:
                cid = getattr(settings, 'PERIONE_EINV_LIVE_CLIENT_ID', '')
                csec = getattr(settings, 'PERIONE_EINV_LIVE_CLIENT_SECRET', '')
                email = getattr(settings, 'PERIONE_LIVE_EMAIL', '')
            return PeriOneCredentials(
                service=service,
                mode='live',
                base_url=base_url,
                email=email,
                client_id=cid,
                client_secret=csec,
                username=cfg.nic_username,
                password=cfg.get_nic_password(),
                gstin=cfg.gstin or getattr(self.tenant, 'gstin', '') or '',
                ip_address=getattr(settings, 'PERIONE_SANDBOX_IP_ADDRESS', '0.0.0.0'),
            )

        # Sandbox Demo Mode: zero user setup required — Cenvora-managed env creds
        base_url = getattr(settings, 'PERIONE_SANDBOX_BASE_URL', 'https://staging.perione.in')
        if service == 'eway':
            cid = getattr(settings, 'PERIONE_EWAY_SANDBOX_CLIENT_ID', '')
            csec = getattr(settings, 'PERIONE_EWAY_SANDBOX_CLIENT_SECRET', '')
        else:
            cid = getattr(settings, 'PERIONE_EINV_SANDBOX_CLIENT_ID', '')
            csec = getattr(settings, 'PERIONE_EINV_SANDBOX_CLIENT_SECRET', '')
        return PeriOneCredentials(
            service=service,
            mode='sandbox',
            base_url=base_url,
            email=getattr(settings, 'PERIONE_SANDBOX_EMAIL', ''),
            client_id=cid,
            client_secret=csec,
            username=getattr(settings, 'PERIONE_SANDBOX_USERNAME', ''),
            password=getattr(settings, 'PERIONE_SANDBOX_PASSWORD', ''),
            gstin=getattr(settings, 'PERIONE_SANDBOX_GSTIN', '29AARFB4347G000'),
            ip_address=getattr(settings, 'PERIONE_SANDBOX_IP_ADDRESS', '0.0.0.0'),
        )

    def _consume_quota(self, config: TenantPeriOneConfig, is_demo: bool) -> None:
        if is_demo:
            return
        current_month = datetime.now().strftime('%Y-%m')
        with transaction.atomic():
            locked = TenantPeriOneConfig.objects.select_for_update().get(pk=config.pk)
            if locked.quota_reset_month != current_month:
                locked.used_credits = 0
                locked.quota_reset_month = current_month
                locked.save(update_fields=['used_credits', 'quota_reset_month', 'updated_at'])
            if locked.used_credits >= locked.monthly_quota:
                raise PeriOneQuotaExceededError(
                    'Monthly PeriOne compliance API quota exceeded. Upgrade plan or configure BYOK.',
                    status_code=402,
                )
            TenantPeriOneConfig.objects.filter(pk=locked.pk).update(used_credits=F('used_credits') + 1)

    def _execute(
        self,
        service: str,
        action: str,
        live_fn: Callable[[PeriOneClient], tuple[dict[str, Any], int]],
        simulated_fn: Callable[[], dict[str, Any]],
        *,
        idempotency_key: str = '',
        reference_model: str = '',
        reference_id: str = '',
        consume_credit: bool = True,
    ) -> dict[str, Any]:
        cfg = self.get_or_create_config()
        is_demo = cfg.mode != 'live'
        creds = self.resolve_credentials(service, cfg)
        if consume_credit:
            self._consume_quota(cfg, is_demo=is_demo)

        started = time.monotonic()
        if not creds.is_configured:
            if is_demo:
                data = simulated_fn()
                latency_ms = int((time.monotonic() - started) * 1000)
                PeriOneUsageLog.objects.create(
                    tenant=self.tenant,
                    service=service,
                    action=action,
                    status='simulated',
                    is_demo=True,
                    http_status=200,
                    latency_ms=latency_ms,
                    idempotency_key=idempotency_key,
                    reference_model=reference_model,
                    reference_id=str(reference_id) if reference_id else '',
                )
                return {**data, '_meta': {'mode': 'sandbox', 'is_demo': True, 'simulated': True}}
            raise PeriOneAPIError(
                'Live PeriOne/NIC credentials are not configured for this tenant. Connect your GSTIN first.',
                status_code=400,
            )

        client = PeriOneClient(creds)
        try:
            data, http_status = live_fn(client)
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
            return {**data, '_meta': {'mode': cfg.mode, 'is_demo': is_demo, 'simulated': False}}
        except PeriOneAPIError as exc:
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
                error_message=exc.message[:1000],
            )
            raise

    # ─── E-Way Bill Core v1 ─────────────────────────────────────────────────

    def generate_eway_bill(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute(
            'eway',
            'genewaybill',
            lambda c: c.request_eway('POST', 'genewaybill', json_body=payload),
            lambda: simulated_generate_eway_bill(payload),
            **meta,
        )

    def update_part_b(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute(
            'eway',
            'vehewb',
            lambda c: c.request_eway('POST', 'vehewb', json_body=payload),
            lambda: simulated_update_part_b(payload),
            **meta,
        )

    def cancel_eway_bill(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute(
            'eway',
            'canewb',
            lambda c: c.request_eway('POST', 'canewb', json_body=payload),
            lambda: simulated_cancel_eway_bill(payload),
            **meta,
        )

    def extend_eway_validity(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute(
            'eway',
            'extendvalidity',
            lambda c: c.request_eway('POST', 'extendvalidity', json_body=payload),
            lambda: simulated_extend_validity(payload),
            **meta,
        )

    def get_eway_bill_details(self, ewb_no: str, **meta) -> dict[str, Any]:
        return self._execute(
            'eway',
            'getewaybill',
            lambda c: c.request_eway('GET', 'getewaybill', params={'ewbNo': ewb_no}),
            lambda: {'status_cd': '1', 'ewbNo': ewb_no, 'status': 'ACT', 'is_simulated': True},
            consume_credit=False,
            **meta,
        )

    # ─── GSTIN & HSN Lookups (cached) ───────────────────────────────────────

    def get_gstin_details(self, gstin: str) -> dict[str, Any]:
        normalized = (gstin or '').strip().upper()
        cache_key = f'perione:gstin:{normalized}'
        cached = cache.get(cache_key)
        if cached:
            return cached
        res = self._execute(
            'gst',
            'getgstindetails',
            lambda c: c.request_eway('GET', 'getgstindetails', params={'GSTIN': normalized}),
            lambda: simulated_gstin_details(normalized),
            reference_model='GSTIN',
            reference_id=normalized,
            consume_credit=False,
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
            'gst',
            'gethsndetailsbyhsncode',
            lambda c: c.request_eway('GET', 'gethsndetailsbyhsncode', params={'hsncode': normalized}),
            lambda: simulated_hsn_details(normalized),
            reference_model='HSN',
            reference_id=normalized,
            consume_credit=False,
        )
        cache.set(cache_key, res, timeout=86400)
        return res

    # ─── e-Invoice Core v1 ──────────────────────────────────────────────────

    def generate_einvoice(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute(
            'einvoice',
            'GENERATE',
            lambda c: c.request_einvoice('POST', 'GENERATE', json_body=payload),
            lambda: simulated_generate_einvoice(payload),
            **meta,
        )

    def generate_eway_bill_by_irn(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute(
            'einvoice',
            'GENERATE_EWAYBILL',
            lambda c: c.request_einvoice('POST', 'GENERATE_EWAYBILL', json_body=payload),
            lambda: simulated_generate_eway_bill(payload),
            **meta,
        )

    def cancel_einvoice(self, payload: dict[str, Any], **meta) -> dict[str, Any]:
        return self._execute(
            'einvoice',
            'CANCEL',
            lambda c: c.request_einvoice('POST', 'CANCEL', json_body=payload),
            lambda: {'status_cd': '1', 'Irn': payload.get('Irn'), 'CancelDate': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'is_simulated': True},
            **meta,
        )
