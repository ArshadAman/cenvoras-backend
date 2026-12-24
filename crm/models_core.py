import re
import uuid

from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.db import models
from django.db.models import Q
from django.utils import timezone


def normalize_phone(phone: str) -> str:
    """Strip non-digits and keep last 10–15 digits for fast phone deduplication."""
    digits = re.sub(r'\D+', '', phone or '')
    return digits[-15:] if digits else ''


class CRMSettings(models.Model):
    """Per-tenant CRM configuration and onboarding state."""

    INDUSTRY_CHOICES = [
        ('b2b_distribution', 'B2B Wholesale / Distribution'),
        ('real_estate', 'Construction & Real Estate'),
        ('software_agency', 'Software / IT Agency'),
        ('digital_marketing', 'Digital Marketing Agency'),
        ('general_b2b', 'General B2B'),
        ('custom', 'Custom'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_settings',
    )
    industry_template = models.CharField(
        max_length=40,
        choices=INDUSTRY_CHOICES,
        default='general_b2b',
    )
    onboarding_completed = models.BooleanField(default=False)
    default_currency = models.CharField(max_length=3, default='INR')
    rotten_deal_days_default = models.PositiveSmallIntegerField(default=14)
    auto_assign_round_robin = models.BooleanField(default=True)
    terminology_labels = models.JSONField(default=dict, blank=True)
    document_branding = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'CRM Settings'
        verbose_name_plural = 'CRM Settings'

    def __str__(self):
        return f"CRMSettings({self.tenant_id})"


class CustomFieldDefinition(models.Model):
    """Tenant-defined custom field schema for CRM entities."""

    ENTITY_CHOICES = [
        ('lead', 'Lead'),
        ('contact', 'Contact'),
        ('account', 'Account'),
        ('deal', 'Deal'),
        ('invoice', 'Invoice'),
    ]
    FIELD_TYPE_CHOICES = [
        ('text', 'Text'),
        ('number', 'Number'),
        ('currency', 'Currency'),
        ('date', 'Date'),
        ('datetime', 'Date & Time'),
        ('select', 'Single Select'),
        ('multiselect', 'Multi Select'),
        ('checkbox', 'Checkbox'),
        ('url', 'URL'),
        ('phone', 'Phone'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_custom_fields',
        db_index=True,
    )
    entity_type = models.CharField(max_length=20, choices=ENTITY_CHOICES)
    key = models.SlugField(max_length=64)
    label = models.CharField(max_length=100)
    field_type = models.CharField(max_length=20, choices=FIELD_TYPE_CHOICES, default='text')
    options = models.JSONField(default=list, blank=True)
    is_required = models.BooleanField(default=False)
    show_in_list = models.BooleanField(default=False)
    order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['entity_type', 'order', 'label']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'entity_type', 'key'],
                name='uniq_crm_custom_field_key',
            ),
        ]
        indexes = [
            models.Index(
                fields=['tenant', 'entity_type', 'is_active', 'order'],
                name='idx_crm_cf_lookup',
            ),
        ]

    def __str__(self):
        return f"{self.entity_type}.{self.key}"


class Account(models.Model):
    """Organization / company record in Cenvora CRM."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_accounts',
        db_index=True,
    )
    name = models.CharField(max_length=200)
    industry = models.CharField(max_length=100, blank=True, default='')
    website = models.URLField(max_length=255, blank=True, default='')
    phone = models.CharField(max_length=20, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    gstin = models.CharField(max_length=15, blank=True, default='')
    address = models.TextField(blank=True, default='')
    city = models.CharField(max_length=100, blank=True, default='')
    state = models.CharField(max_length=100, blank=True, default='')
    country = models.CharField(max_length=2, default='IN')
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='owned_crm_accounts',
    )
    billing_customer_id = models.UUIDField(null=True, blank=True)
    custom_data = models.JSONField(default=dict, blank=True)
    is_deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'is_deleted', '-created_at'], name='idx_crm_acc_tenant_created'),
            models.Index(fields=['tenant', 'owner', 'is_deleted'], name='idx_crm_acc_owner'),
            GinIndex(fields=['custom_data'], name='gin_crm_account_custom_data'),
        ]

    def __str__(self):
        return self.name


class Contact(models.Model):
    """Individual person record in Cenvora CRM."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_contacts',
        db_index=True,
    )
    account = models.ForeignKey(
        Account,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='contacts',
    )
    lead_origin = models.OneToOneField(
        'lead_ops.Lead',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='converted_contact',
    )
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    phone = models.CharField(max_length=20, blank=True, default='')
    normalized_phone = models.CharField(max_length=20, blank=True, default='')
    whatsapp_number = models.CharField(max_length=20, blank=True, default='')
    designation = models.CharField(max_length=120, blank=True, default='')
    source = models.CharField(max_length=60, blank=True, default='manual')
    tags = models.JSONField(default=list, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='owned_crm_contacts',
    )
    do_not_call = models.BooleanField(default=False)
    do_not_email = models.BooleanField(default=False)
    custom_data = models.JSONField(default=dict, blank=True)
    last_contacted_at = models.DateTimeField(null=True, blank=True)
    is_deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=['tenant', 'normalized_phone'],
                condition=Q(is_deleted=False),
                name='idx_crm_contact_phone_active',
            ),
            models.Index(
                fields=['tenant', 'email'],
                condition=Q(is_deleted=False),
                name='idx_crm_contact_email_active',
            ),
            models.Index(fields=['tenant', 'account', 'is_deleted'], name='idx_crm_contact_account'),
            models.Index(fields=['tenant', '-last_contacted_at'], name='idx_crm_contact_last_seen'),
            GinIndex(fields=['custom_data'], name='gin_crm_contact_custom_data'),
            GinIndex(fields=['tags'], name='gin_crm_contact_tags'),
        ]

    def save(self, *args, **kwargs):
        self.normalized_phone = normalize_phone(self.phone)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.first_name} {self.last_name}".strip()


class Pipeline(models.Model):
    """Sales deal pipeline per tenant."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_pipelines',
        db_index=True,
    )
    name = models.CharField(max_length=120)
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-is_default', 'name']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'name'], name='uniq_crm_pipeline_name'),
        ]

    def __str__(self):
        return self.name


class PipelineStage(models.Model):
    """Ordered stage within a Pipeline with win probability and rotting threshold."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    pipeline = models.ForeignKey(
        Pipeline,
        on_delete=models.CASCADE,
        related_name='stages',
    )
    name = models.CharField(max_length=100)
    order = models.PositiveSmallIntegerField(default=0)
    win_probability = models.PositiveSmallIntegerField(default=20)
    is_won = models.BooleanField(default=False)
    is_lost = models.BooleanField(default=False)
    rotten_days = models.PositiveSmallIntegerField(default=14)
    color = models.CharField(max_length=7, default='#3B82F6')

    class Meta:
        ordering = ['order', 'name']
        constraints = [
            models.CheckConstraint(
                condition=Q(win_probability__lte=100),
                name='chk_crm_stage_prob_lte_100',
            ),
            models.CheckConstraint(
                condition=~(Q(is_won=True) & Q(is_lost=True)),
                name='chk_crm_stage_not_won_and_lost',
            ),
        ]
        indexes = [
            models.Index(fields=['pipeline', 'order'], name='idx_crm_stage_order'),
        ]

    def __str__(self):
        return f"{self.pipeline.name} -> {self.name}"


class Deal(models.Model):
    """Sales opportunity tracked on a Kanban Pipeline."""

    STATUS_CHOICES = [
        ('open', 'Open'),
        ('won', 'Won'),
        ('lost', 'Lost'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_deals',
        db_index=True,
    )
    pipeline = models.ForeignKey(
        Pipeline,
        on_delete=models.PROTECT,
        related_name='deals',
    )
    stage = models.ForeignKey(
        PipelineStage,
        on_delete=models.PROTECT,
        related_name='deals',
    )
    stage_entered_at = models.DateTimeField(default=timezone.now)
    account = models.ForeignKey(
        Account,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='deals',
    )
    primary_contact = models.ForeignKey(
        Contact,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='deals',
    )
    lead_origin = models.ForeignKey(
        'lead_ops.Lead',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='converted_deals',
    )
    title = models.CharField(max_length=200)
    value = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    currency = models.CharField(max_length=3, default='INR')
    expected_close_date = models.DateField(null=True, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='owned_crm_deals',
    )
    assigned_employee = models.ForeignKey(
        'hr.Employee',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_crm_deals',
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='open')
    closed_at = models.DateTimeField(null=True, blank=True)
    lost_reason = models.CharField(max_length=255, blank=True, default='')
    source = models.CharField(max_length=60, blank=True, default='')
    is_locked = models.BooleanField(default=False)
    is_rotten = models.BooleanField(default=False)
    last_activity_at = models.DateTimeField(default=timezone.now)
    billing_quotation_id = models.UUIDField(null=True, blank=True)
    billing_invoice_id = models.UUIDField(null=True, blank=True)
    custom_data = models.JSONField(default=dict, blank=True)
    is_deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=['tenant', 'pipeline', 'stage', 'is_deleted'],
                name='idx_crm_deal_kanban',
            ),
            models.Index(
                fields=['tenant', 'status', 'expected_close_date'],
                condition=Q(is_deleted=False),
                name='idx_crm_deal_forecast',
            ),
            models.Index(
                fields=['tenant', 'owner', 'status'],
                condition=Q(is_deleted=False),
                name='idx_crm_deal_owner',
            ),
            models.Index(
                fields=['status', 'last_activity_at'],
                condition=Q(status='open', is_deleted=False),
                name='idx_crm_deal_rotten_scan',
            ),
            GinIndex(fields=['custom_data'], name='gin_crm_deal_custom_data'),
        ]

    def __str__(self):
        return self.title
