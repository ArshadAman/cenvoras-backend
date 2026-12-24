import hashlib
import secrets
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from crm.meta_crypto import decrypt_meta_token, encrypt_meta_token

DEFAULT_VISIBLE_SECTIONS = {
    'proposals': True,
    'contracts': True,
    'approvals': True,
    'invoices': True,
    'files': True,
    'tasks': True,
    'meetings': True,
}


def hash_secret(raw_value: str) -> str:
    """Return a SHA-256 hex digest for OTP codes and opaque portal session tokens."""
    return hashlib.sha256(raw_value.encode('utf-8')).hexdigest()


def generate_portal_token() -> str:
    return secrets.token_urlsafe(32)


def generate_otp_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def default_visible_sections() -> dict:
    return dict(DEFAULT_VISIBLE_SECTIONS)


class ClientPortalSettings(models.Model):
    """Per-tenant branding, visible sections, and payment checkout config for /p/:slug."""

    PAYMENT_PROVIDER_CHOICES = [
        ('none', 'Disabled'),
        ('upi_qr', 'Manual UPI QR'),
        ('cashfree', 'Cashfree'),
        ('razorpay', 'Razorpay'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_portal_settings',
    )
    slug = models.SlugField(max_length=80, unique=True)
    is_enabled = models.BooleanField(default=True)
    brand_name = models.CharField(max_length=150, blank=True, default='')
    logo_url = models.URLField(max_length=500, blank=True, default='')
    primary_color = models.CharField(max_length=16, default='#0F172A')
    welcome_message = models.TextField(blank=True, default='')
    visible_sections = models.JSONField(default=default_visible_sections, blank=True)
    enable_whatsapp_otp = models.BooleanField(default=False)
    enable_tips = models.BooleanField(default=False)
    payment_provider = models.CharField(
        max_length=20,
        choices=PAYMENT_PROVIDER_CHOICES,
        default='upi_qr',
    )
    upi_vpa = models.CharField(max_length=120, blank=True, default='')
    upi_payee_name = models.CharField(max_length=120, blank=True, default='')
    gateway_key_id_encrypted = models.TextField(blank=True, default='')
    gateway_secret_encrypted = models.TextField(blank=True, default='')
    webhook_secret_encrypted = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Client Portal Settings'
        verbose_name_plural = 'Client Portal Settings'

    def set_gateway_credentials(
        self,
        key_id: str | None = None,
        secret: str | None = None,
        webhook_secret: str | None = None,
    ) -> None:
        if key_id is not None:
            self.gateway_key_id_encrypted = encrypt_meta_token(key_id)
        if secret is not None:
            self.gateway_secret_encrypted = encrypt_meta_token(secret)
        if webhook_secret is not None:
            self.webhook_secret_encrypted = encrypt_meta_token(webhook_secret)

    def get_gateway_credentials(self) -> dict[str, str]:
        return {
            'key_id': decrypt_meta_token(self.gateway_key_id_encrypted) if self.gateway_key_id_encrypted else '',
            'secret': decrypt_meta_token(self.gateway_secret_encrypted) if self.gateway_secret_encrypted else '',
            'webhook_secret': decrypt_meta_token(self.webhook_secret_encrypted) if self.webhook_secret_encrypted else '',
        }

    def __str__(self):
        return f"Portal({self.slug})"


class ClientPortalOTP(models.Model):
    """Short-lived, hashed 6-digit OTP for passwordless client portal login."""

    CHANNEL_CHOICES = [
        ('email', 'Email'),
        ('whatsapp', 'WhatsApp'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_portal_otps',
    )
    contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.CASCADE,
        related_name='portal_otps',
    )
    channel = models.CharField(max_length=15, choices=CHANNEL_CHOICES, default='email')
    destination = models.CharField(max_length=200)
    code_hash = models.CharField(max_length=64)
    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=5)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=['tenant', 'contact', '-created_at'],
                name='idx_crm_portal_otp_lookup',
            ),
        ]

    @property
    def is_expired(self) -> bool:
        return timezone.now() >= self.expires_at

    def __str__(self):
        return f"OTP({self.contact_id}, {self.channel})"


class ClientPortalSession(models.Model):
    """Opaque client portal session scoped strictly to one Contact (and optional Account)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_portal_sessions',
    )
    contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.CASCADE,
        related_name='portal_sessions',
    )
    account = models.ForeignKey(
        'crm.Account',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='portal_sessions',
    )
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['token_hash'], name='idx_crm_portal_sess_tok'),
        ]

    @property
    def is_valid(self) -> bool:
        return self.revoked_at is None and timezone.now() < self.expires_at


class PromoCode(models.Model):
    """Tenant-scoped promotional discount code usable on AgencyInvoice checkout."""

    DISCOUNT_TYPE_CHOICES = [
        ('percent', 'Percentage'),
        ('fixed', 'Fixed Amount'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_promo_codes',
    )
    code = models.CharField(max_length=40)
    discount_type = models.CharField(max_length=10, choices=DISCOUNT_TYPE_CHOICES, default='percent')
    value = models.DecimalField(max_digits=12, decimal_places=2)
    max_uses = models.PositiveIntegerField(null=True, blank=True)
    used_count = models.PositiveIntegerField(default=0)
    valid_until = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'code'],
                name='uniq_crm_promo_code',
            ),
        ]

    def __str__(self):
        return f"{self.code} ({self.discount_type}: {self.value})"


class ProposalSignature(models.Model):
    """Legally auditable e-signature record for an accepted AgencyQuote proposal/contract."""

    SIGNATURE_TYPE_CHOICES = [
        ('drawn', 'Drawn Signature'),
        ('typed', 'Typed Signature'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_proposal_signatures',
    )
    quote = models.OneToOneField(
        'crm.AgencyQuote',
        on_delete=models.CASCADE,
        related_name='signature',
    )
    signer_name = models.CharField(max_length=150)
    signer_email = models.EmailField()
    signature_type = models.CharField(max_length=10, choices=SIGNATURE_TYPE_CHOICES, default='typed')
    signature_data = models.TextField()
    selected_options_json = models.JSONField(default=dict, blank=True)
    consent_text = models.TextField()
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True, default='')
    document_sha256 = models.CharField(max_length=64)
    signed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-signed_at']

    def __str__(self):
        return f"Signature({self.quote.quote_number}, {self.signer_email})"


class QuotePaymentSchedule(models.Model):
    """Milestone payment schedule attached to an AgencyQuote (auto-spawns deposit invoice on sign)."""

    DUE_RULE_CHOICES = [
        ('on_signature', 'Due on Signature'),
        ('net_days', 'Net Days After Signature'),
        ('fixed_date', 'Fixed Date'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    quote = models.ForeignKey(
        'crm.AgencyQuote',
        on_delete=models.CASCADE,
        related_name='payment_schedules',
    )
    order = models.PositiveSmallIntegerField(default=0)
    label = models.CharField(max_length=150)
    percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    due_rule = models.CharField(max_length=20, choices=DUE_RULE_CHOICES, default='on_signature')
    due_days = models.PositiveSmallIntegerField(default=0)
    fixed_due_date = models.DateField(null=True, blank=True)
    generated_invoice = models.ForeignKey(
        'crm.AgencyInvoice',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='source_schedule_items',
    )

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return f"{self.quote.quote_number} - {self.label}"


class AssetCollection(models.Model):
    """Reusable collection of deliverables, design proofs, templates, or files."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_asset_collections',
    )
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class ClientApproval(models.Model):
    """Deliverable/proof approval request shared in the Client Portal for feedback."""

    STATUS_CHOICES = [
        ('pending', 'Pending Review'),
        ('approved', 'Approved'),
        ('changes_requested', 'Changes Requested'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_client_approvals',
    )
    collection = models.ForeignKey(
        AssetCollection,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approvals',
    )
    deal = models.ForeignKey(
        'crm.Deal',
        on_delete=models.CASCADE,
        related_name='client_approvals',
    )
    contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='client_approvals',
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True, default='')
    file_url = models.URLField(max_length=500, blank=True, default='')
    external_url = models.URLField(max_length=500, blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    client_comment = models.TextField(blank=True, default='')
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=['tenant', 'deal', 'status'],
                name='idx_crm_approval_deal_status',
            ),
        ]

    def __str__(self):
        return f"{self.title} ({self.status})"


class DealExpense(models.Model):
    """Expense logged against a CRM Deal for real net profit tracking & approval."""

    APPROVAL_STATUS_CHOICES = [
        ('pending', 'Pending Approval'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_deal_expenses',
    )
    deal = models.ForeignKey(
        'crm.Deal',
        on_delete=models.CASCADE,
        related_name='expenses',
    )
    category = models.CharField(max_length=80, default='General')
    description = models.CharField(max_length=255)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    incurred_date = models.DateField(default=timezone.localdate)
    receipt_url = models.URLField(max_length=500, blank=True, default='')
    approval_status = models.CharField(
        max_length=15,
        choices=APPROVAL_STATUS_CHOICES,
        default='pending',
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_crm_expenses',
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_crm_expenses',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-incurred_date', '-created_at']
        indexes = [
            models.Index(
                fields=['tenant', 'deal', 'approval_status'],
                name='idx_crm_deal_exp_status',
            ),
        ]

    def __str__(self):
        return f"{self.deal_id} - {self.description} ({self.amount})"
