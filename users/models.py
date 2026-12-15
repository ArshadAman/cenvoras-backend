from django.contrib.auth.models import AbstractUser
from django.db import models
import uuid

class SubscriptionStatus(models.TextChoices):
    TRIAL = 'trial', 'Trial'
    ACTIVE = 'active', 'Active'
    EXPIRED = 'expired', 'Expired'
    CANCELLED = 'cancelled', 'Cancelled'

class CountryChoices(models.TextChoices):
    IN = 'IN', 'India'
    AE = 'AE', 'United Arab Emirates'

class CurrencyChoices(models.TextChoices):
    INR = 'INR', 'Indian Rupee (₹)'
    AED = 'AED', 'UAE Dirham (د.إ)'

class User(AbstractUser):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    
    # Core signup fields
    phone = models.CharField(max_length=15, null=True, blank=True, help_text="Phone number for login recovery and communication")
    business_name = models.CharField(max_length=100, blank=True, null=True, help_text="Business/Shop name (appears on invoices)")
    invoice_prefix = models.CharField(max_length=20, default='INV', help_text="Default invoice prefix for this user")
    quotation_prefix = models.CharField(max_length=20, default='QT', help_text="Default quotation prefix for this user")
    delivery_challan_prefix = models.CharField(max_length=20, default='DC', help_text="Default delivery challan prefix for this user")
    sales_order_prefix = models.CharField(max_length=20, default='SO', help_text="Default sales order prefix for this user")
    
    # Regional Settings
    country = models.CharField(max_length=2, choices=CountryChoices.choices, default=CountryChoices.IN, help_text="Active country for the shop")
    currency = models.CharField(max_length=3, choices=CurrencyChoices.choices, default=CurrencyChoices.INR, help_text="Active currency for the shop")
    
    # Tax fields
    gstin = models.CharField(max_length=15, blank=True, null=True, help_text="GST Identification Number (optional, for India)")
    BUSINESS_TYPE_CHOICES = [
        ('goods_only', 'Goods only'),
        ('services', 'Services'),
        ('mixed', 'Goods and services'),
    ]
    business_type = models.CharField(
        max_length=20, choices=BUSINESS_TYPE_CHOICES, blank=True, null=True, default=None,
        help_text="Drives the GST registration threshold. Null = conservative ₹20L (services) rule.",
    )
    pan_number = models.CharField(max_length=20, blank=True, null=True, help_text="PAN Number (optional, for India)")
    trn = models.CharField(max_length=15, blank=True, null=True, help_text="Tax Registration Number (15-digit for UAE)")
    is_vat_registered = models.BooleanField(default=False, help_text="Is the business VAT registered? (for UAE)")
    # UAT P1 item 4 (Rudra CA): round sales invoice totals to the rupee (half up) by default.
    auto_round_off = models.BooleanField(default=True, help_text="Round invoice totals to the nearest rupee (half up)")
    # UAT P1 item 13 (Rudra CA): Regular / Composition / Not registered. Null = not set yet
    # (filled from data by migration 0024; see billing/gst_status.py).
    gst_status = models.CharField(
        max_length=20, null=True, blank=True, default=None,
        choices=[('regular', 'Regular'), ('composition', 'Composition'), ('unregistered', 'Not registered')],
        help_text="Company GST status: drives document title, tax lock and GST returns",
    )
    # Rudra (#216): False for rows the migration filled from data (a composition dealer also has a
    # GSTIN, so 'regular' is only a guess). True once an admin saves the status or setup completes.
    gst_status_confirmed = models.BooleanField(default=False)
    
    # Optional fields (can be added later)
    gem_id = models.CharField(max_length=50, blank=True, null=True, help_text="GEM ID (optional)")
    dl_number = models.CharField(max_length=50, blank=True, null=True, help_text="DL number (optional)")
    business_address = models.TextField(blank=True, null=True, help_text="Complete business address for invoices")
    pincode = models.CharField(max_length=10, blank=True, default='', help_text="6-digit Indian pincode for e-Way Bill / e-Invoice")

    # Bank & Payment fields
    bank_name = models.CharField(max_length=100, blank=True, null=True, help_text="Bank name for invoice payments")
    bank_account_number = models.CharField(max_length=50, blank=True, null=True, help_text="Bank account number")
    bank_ifsc_code = models.CharField(max_length=20, blank=True, null=True, help_text="Bank IFSC code")
    bank_branch = models.CharField(max_length=100, blank=True, null=True, help_text="Bank branch name")
    bank_upi_id = models.CharField(max_length=50, blank=True, null=True, help_text="UPI ID / VPA for payments")
    bank_qr_code = models.TextField(blank=True, null=True, help_text="Base64 encoded or URL of payment QR code")
    bank_accounts = models.JSONField(default=list, blank=True, help_text="Up to 3 bank accounts for invoice billing")
    default_bank_account_sections = models.JSONField(default=dict, blank=True, help_text="Default bank account ID per section")
    default_preview_template_sections = models.JSONField(default=dict, blank=True, help_text="Default preview template format per section")
    
    state = models.CharField(
        max_length=50, 
        blank=True, 
        null=True, 
        help_text="State/Region for tax calculation (Place of Supply)"
    )
    city = models.CharField(
        max_length=100, 
        blank=True, 
        null=True, 
        help_text="City/Town"
    )
    
    # System fields
    subscription_status = models.CharField(
        max_length=20, 
        choices=SubscriptionStatus.choices, 
        default=SubscriptionStatus.TRIAL,
        help_text="Current subscription status"
    )
    trial_ends_at = models.DateTimeField(null=True, blank=True, help_text="When trial period ends")
    is_lifetime_free = models.BooleanField(default=False, help_text="Account is permanently free (VIP/Friends)")
    last_login_at = models.DateTimeField(null=True, blank=True, help_text="Last login timestamp")
    
    # Profile completion tracking
    profile_completed = models.BooleanField(default=False, help_text="Has user completed profile setup")
    
    # Feature 90: Role Based Access Control
    ROLE_CHOICES = (
        ('admin', 'Admin'),
        ('manager', 'Manager'),
        ('salesman', 'Salesman'),
        ('accountant', 'Accountant'),
        ('hr', 'HR'),
        ('employee', 'Employee'),
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='admin', help_text="User capability role")
    
    # Feature 90: RBAC and Subscriptions
    parent = models.ForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='team')
    
    SUBSCRIPTION_TIERS = (
        ('FREE', 'Free'),
        ('MID', 'Mid'),
        ('PRO', 'Pro'),
    )
    subscription_tier = models.CharField(max_length=10, choices=SUBSCRIPTION_TIERS, default='FREE', help_text="Subscription tier for limits")
    
    permissions = models.JSONField(default=dict, blank=True, help_text="Granular permissions for managers")
    
    def __str__(self):
        return f"{self.business_name} ({self.username})" if self.business_name else self.username
    
    @property
    def is_trial_active(self):
        """Check if user is in active trial period"""
        tenant = self.active_tenant
        if tenant.is_lifetime_free:
            return False  # Not in trial, they're free forever
        if tenant.subscription_status != SubscriptionStatus.TRIAL:
            return False
        if not tenant.trial_ends_at:
            return True  # No expiry set yet
        from django.utils import timezone
        return timezone.now() < tenant.trial_ends_at
    
    @property
    def has_active_subscription(self):
        """Check if user has access to full features (paid, trial, or lifetime free)"""
        tenant = self.active_tenant
        if tenant.is_lifetime_free:
            return True  # VIP - always has access
        if tenant.subscription_status == SubscriptionStatus.ACTIVE:
            return True
        if self.is_trial_active:
            return True
        return False
    
    @property
    def active_tenant(self):
        """Returns the parent if this is a manager/team member, otherwise self."""
        return self.parent if self.parent else self

    @property
    def can_generate_gst_invoice(self):
        """Check if user can generate GST-compliant invoices"""
        tenant = self.active_tenant
        return bool(tenant.gstin and tenant.business_address)
    
    def mark_profile_completed(self):
        """Mark profile completed only when required fields are filled; clear otherwise."""
        from users.address_utils import is_meaningful_address
        required_ok = bool(
            (self.business_name or '').strip() and is_meaningful_address(self.business_address)
        )
        if self.profile_completed != required_ok:
            self.profile_completed = required_ok
            self.save(update_fields=['profile_completed'])

class ActionLog(models.Model):
    """
    Audit Trail for critical actions (Enterprise Requirement)
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    action = models.CharField(max_length=50) # CREATE, UPDATE, DELETE
    model_name = models.CharField(max_length=100)
    object_id = models.CharField(max_length=100)
    details = models.JSONField(default=dict)
    timestamp = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user} - {self.action} {self.model_name} at {self.timestamp}"
