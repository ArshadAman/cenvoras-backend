import secrets
import uuid

from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.db import models
from django.utils import timezone


def generate_public_quote_token() -> str:
    """Return a URL-safe token for client-facing AgencyQuote approval links."""
    return secrets.token_urlsafe(32)


BILLING_UNIT_CHOICES = [
    ('fixed', 'Fixed Fee'),
    ('hourly', 'Hourly'),
    ('monthly_retainer', 'Monthly Retainer'),
    ('milestone', 'Milestone'),
    ('sq_ft', 'Per Sq. Ft.'),
    ('unit', 'Unit'),
]


class AgencyQuote(models.Model):
    """Service/BOQ proposal & quotation for agencies (non-inventory, SAC + GST)."""

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('sent', 'Sent'),
        ('viewed', 'Viewed'),
        ('accepted', 'Accepted'),
        ('rejected', 'Rejected'),
        ('expired', 'Expired'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_agency_quotes',
        db_index=True,
    )
    quote_number = models.CharField(max_length=30)
    deal = models.ForeignKey(
        'crm.Deal',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='agency_quotes',
    )
    account = models.ForeignKey(
        'crm.Account',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='agency_quotes',
    )
    contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='agency_quotes',
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='owned_crm_quotes',
    )
    title = models.CharField(max_length=200)
    public_token = models.CharField(
        max_length=64,
        unique=True,
        default=generate_public_quote_token,
    )
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='draft')
    issue_date = models.DateField(default=timezone.localdate)
    valid_until = models.DateField(null=True, blank=True)
    viewed_at = models.DateTimeField(null=True, blank=True)
    responded_at = models.DateTimeField(null=True, blank=True)
    client_response_note = models.TextField(blank=True, default='')
    currency = models.CharField(max_length=3, default='INR')
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    discount_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    place_of_supply = models.CharField(max_length=50, blank=True, default='')
    terms_and_conditions = models.TextField(blank=True, default='')
    notes = models.TextField(blank=True, default='')
    sections_json = models.JSONField(default=list, blank=True)
    packages_json = models.JSONField(default=list, blank=True)
    requires_signature = models.BooleanField(default=False)
    deposit_on_sign_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'quote_number'],
                name='uniq_crm_agency_quote_number',
            ),
        ]
        indexes = [
            models.Index(
                fields=['tenant', 'status', '-created_at'],
                name='idx_crm_quote_status',
            ),
            models.Index(fields=['deal'], name='idx_crm_quote_deal'),
        ]

    def __str__(self):
        return f"{self.quote_number} - {self.title}"


class AgencyQuoteItem(models.Model):
    """Line item for an AgencyQuote."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    quote = models.ForeignKey(
        AgencyQuote,
        on_delete=models.CASCADE,
        related_name='items',
    )
    order = models.PositiveSmallIntegerField(default=0)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default='')
    sac_code = models.CharField(max_length=10, default='9983')
    billing_unit = models.CharField(
        max_length=20,
        choices=BILLING_UNIT_CHOICES,
        default='fixed',
    )
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1)
    unit_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=18)
    tax_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    line_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return self.name


class AgencyInvoice(models.Model):
    """Service, milestone, or retainer invoice for agencies (non-inventory)."""

    TYPE_CHOICES = [
        ('standard', 'Standard'),
        ('milestone_advance', 'Milestone / Advance'),
        ('retainer_recurring', 'Monthly Retainer'),
        ('final_settlement', 'Final Settlement'),
    ]
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('sent', 'Sent'),
        ('partial', 'Partially Paid'),
        ('paid', 'Paid'),
        ('overdue', 'Overdue'),
        ('void', 'Void'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_agency_invoices',
        db_index=True,
    )
    invoice_number = models.CharField(max_length=30)
    quote = models.ForeignKey(
        AgencyQuote,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invoices',
    )
    deal = models.ForeignKey(
        'crm.Deal',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='agency_invoices',
    )
    account = models.ForeignKey(
        'crm.Account',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='agency_invoices',
    )
    contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='agency_invoices',
    )
    invoice_type = models.CharField(
        max_length=25,
        choices=TYPE_CHOICES,
        default='standard',
    )
    milestone_label = models.CharField(max_length=120, blank=True, default='')
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='draft')
    issue_date = models.DateField(default=timezone.localdate)
    due_date = models.DateField(default=timezone.localdate)
    currency = models.CharField(max_length=3, default='INR')
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    amount_paid = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    balance_due = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    place_of_supply = models.CharField(max_length=50, blank=True, default='')
    promo_code = models.ForeignKey(
        'crm.PromoCode',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invoices',
    )
    promo_discount_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tip_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    payment_link_url = models.URLField(max_length=500, blank=True, default='')
    gateway_order_id = models.CharField(max_length=120, blank=True, default='', db_index=True)
    upi_qr_payload = models.TextField(blank=True, default='')
    erp_invoice_id = models.UUIDField(null=True, blank=True)
    custom_data = models.JSONField(default=dict, blank=True)
    notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'invoice_number'],
                name='uniq_crm_agency_invoice_number',
            ),
        ]
        indexes = [
            models.Index(
                fields=['tenant', 'status', 'due_date'],
                name='idx_crm_inv_status_due',
            ),
            GinIndex(fields=['custom_data'], name='gin_crm_inv_custom_data'),
        ]

    def __str__(self):
        return self.invoice_number


class AgencyInvoiceItem(models.Model):
    """Line item for an AgencyInvoice."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice = models.ForeignKey(
        AgencyInvoice,
        on_delete=models.CASCADE,
        related_name='items',
    )
    order = models.PositiveSmallIntegerField(default=0)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default='')
    sac_code = models.CharField(max_length=10, default='9983')
    billing_unit = models.CharField(
        max_length=20,
        choices=BILLING_UNIT_CHOICES,
        default='fixed',
    )
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1)
    unit_price = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=18)
    tax_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    line_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return self.name


class AgencyPayment(models.Model):
    """Recorded payment against an AgencyInvoice."""

    METHOD_CHOICES = [
        ('upi', 'UPI'),
        ('bank_transfer', 'Bank Transfer (NEFT/RTGS/IMPS)'),
        ('card', 'Card'),
        ('cash', 'Cash'),
        ('cheque', 'Cheque'),
        ('cashfree', 'Cashfree Payment Link'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_agency_payments',
        db_index=True,
    )
    invoice = models.ForeignKey(
        AgencyInvoice,
        on_delete=models.CASCADE,
        related_name='payments',
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    payment_date = models.DateField(default=timezone.localdate)
    method = models.CharField(max_length=20, choices=METHOD_CHOICES, default='upi')
    reference_number = models.CharField(max_length=100, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-payment_date', '-created_at']

    def __str__(self):
        return f"{self.invoice.invoice_number} - {self.amount}"
