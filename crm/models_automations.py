import uuid

from django.conf import settings
from django.db import models


class AutomationFlow(models.Model):
    """Workflow automation flow with optional manager approval gate before execution."""

    TRIGGER_CHOICES = [
        ('lead.created', 'Lead Created'),
        ('deal.stage_changed', 'Deal Stage Changed'),
        ('proposal.signed', 'Proposal Signed'),
        ('invoice.overdue', 'Invoice Overdue'),
        ('ticket.created', 'Ticket Created'),
        ('booking.confirmed', 'Booking Confirmed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_automation_flows',
    )
    name = models.CharField(max_length=150)
    trigger_event = models.CharField(max_length=40, choices=TRIGGER_CHOICES)
    requires_approval = models.BooleanField(default=False)
    nodes_json = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f"{self.name} ({self.trigger_event})"


class AutomationRun(models.Model):
    """Single execution instance of an AutomationFlow (supports approval gating)."""

    STATUS_CHOICES = [
        ('pending_approval', 'Pending Approval'),
        ('running', 'Running'),
        ('completed', 'Completed'),
        ('rejected', 'Rejected'),
        ('failed', 'Failed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_automation_runs',
    )
    flow = models.ForeignKey(
        AutomationFlow,
        on_delete=models.CASCADE,
        related_name='runs',
    )
    payload_json = models.JSONField(default=dict, blank=True)
    log_json = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending_approval')
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_crm_automation_runs',
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']


class EmailCampaign(models.Model):
    """Scheduled broadcast email campaign sent via the tenant's BYO SMTP/ESP channel."""

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('scheduled', 'Scheduled'),
        ('sent', 'Sent'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_email_campaigns',
    )
    channel_account = models.ForeignKey(
        'crm.ChannelAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='email_campaigns',
    )
    name = models.CharField(max_length=150)
    subject = models.CharField(max_length=255)
    body = models.TextField()
    recipient_filter_json = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='draft')
    scheduled_for = models.DateTimeField(null=True, blank=True)
    sent_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']


class ReferralRecord(models.Model):
    """Referral source & commission tracking attached to a Deal."""

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('paid', 'Paid'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_referrals',
    )
    deal = models.ForeignKey(
        'crm.Deal',
        on_delete=models.CASCADE,
        related_name='referrals',
    )
    referred_by_contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='referrals_made',
    )
    commission_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='pending')
    notes = models.TextField(blank=True, default='')
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
