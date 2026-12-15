"""PeriOne models for tenant config, encrypted credentials, and metered usage logs."""
import uuid
from django.conf import settings
from django.db import models
from .encryption import encrypt_secret, decrypt_secret


class TenantPeriOneConfig(models.Model):
    """Per-tenant PeriOne configuration with Sandbox/Live mode and optimistic locking."""

    MODE_CHOICES = [
        ('sandbox', 'Sandbox Demo Mode'),
        ('live', 'Live Production'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='perione_config',
    )
    mode = models.CharField(max_length=12, choices=MODE_CHOICES, default='sandbox')

    # Live NIC GSP sub-user credentials (1-step "Connect GSTIN" flow)
    gstin = models.CharField(max_length=15, blank=True, default='')
    nic_username = models.CharField(max_length=120, blank=True, default='')
    _nic_password = models.TextField(blank=True, default='', db_column='nic_password')

    # Optional Enterprise BYOK overrides (never exposed in serializers)
    byok_email = models.EmailField(blank=True, default='')
    _byok_eway_client_id = models.TextField(blank=True, default='', db_column='byok_eway_client_id')
    _byok_eway_client_secret = models.TextField(blank=True, default='', db_column='byok_eway_client_secret')
    _byok_einv_client_id = models.TextField(blank=True, default='', db_column='byok_einv_client_id')
    _byok_einv_client_secret = models.TextField(blank=True, default='', db_column='byok_einv_client_secret')

    # Feature toggles & compliance rules (Odoo/Zoho-style settings)
    ewaybill_enabled = models.BooleanField(default=True)
    einvoice_enabled = models.BooleanField(default=True)
    auto_generate_on_confirm = models.BooleanField(default=False)
    ewb_threshold = models.DecimalField(max_digits=12, decimal_places=2, default=50000)

    # Quota & metering
    monthly_quota = models.PositiveIntegerField(default=500)
    used_credits = models.PositiveIntegerField(default=0)
    quota_reset_month = models.CharField(max_length=7, blank=True, default='', help_text='YYYY-MM')

    # Optimistic locking
    version = models.PositiveIntegerField(default=1)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'integration_tenant_perione_config'

    def set_nic_password(self, raw: str):
        self._nic_password = encrypt_secret(raw) if raw else ''

    def get_nic_password(self) -> str:
        return decrypt_secret(self._nic_password)

    def set_byok_eway_credentials(self, client_id: str, client_secret: str):
        self._byok_eway_client_id = encrypt_secret(client_id) if client_id else ''
        self._byok_eway_client_secret = encrypt_secret(client_secret) if client_secret else ''

    def get_byok_eway_credentials(self) -> tuple[str, str]:
        return decrypt_secret(self._byok_eway_client_id), decrypt_secret(self._byok_eway_client_secret)

    def set_byok_einv_credentials(self, client_id: str, client_secret: str):
        self._byok_einv_client_id = encrypt_secret(client_id) if client_id else ''
        self._byok_einv_client_secret = encrypt_secret(client_secret) if client_secret else ''

    def get_byok_einv_credentials(self) -> tuple[str, str]:
        return decrypt_secret(self._byok_einv_client_id), decrypt_secret(self._byok_einv_client_secret)

    @property
    def has_byok_eway(self) -> bool:
        return bool(self._byok_eway_client_id and self._byok_eway_client_secret)

    @property
    def has_byok_einv(self) -> bool:
        return bool(self._byok_einv_client_id and self._byok_einv_client_secret)

    @property
    def has_live_nic_auth(self) -> bool:
        return bool(self.gstin and self.nic_username and self._nic_password)

    def __str__(self):
        return f'PeriOneConfig({self.tenant_id}, mode={self.mode}, v={self.version})'


class PeriOneUsageLog(models.Model):
    """Audit & metering log for every PeriOne API call."""

    SERVICE_CHOICES = [
        ('eway', 'E-Way Bill'),
        ('einvoice', 'e-Invoice'),
        ('gst', 'GST / Lookup'),
    ]
    STATUS_CHOICES = [
        ('success', 'Success'),
        ('error', 'Error'),
        ('simulated', 'Simulated Sandbox'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='perione_usage_logs',
    )
    service = models.CharField(max_length=16, choices=SERVICE_CHOICES)
    action = models.CharField(max_length=64, db_index=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, db_index=True)
    is_demo = models.BooleanField(default=True, db_index=True)
    http_status = models.PositiveIntegerField(null=True, blank=True)
    latency_ms = models.PositiveIntegerField(default=0)
    idempotency_key = models.CharField(max_length=160, blank=True, default='', db_index=True)
    reference_model = models.CharField(max_length=64, blank=True, default='')
    reference_id = models.CharField(max_length=64, blank=True, default='')
    error_message = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'integration_perione_usage_log'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'is_demo', '-created_at']),
            models.Index(fields=['tenant', 'idempotency_key']),
        ]

    def __str__(self):
        return f'PeriOneUsageLog({self.service}:{self.action}, {self.status}, demo={self.is_demo})'
