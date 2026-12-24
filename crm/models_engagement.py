import secrets
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q


def generate_webhook_token() -> str:
    """Return a URL-safe random token for WebForm webhook authentication."""
    return secrets.token_urlsafe(32)


class Task(models.Model):
    """Follow-up task, callback, meeting, or site visit linked to CRM records."""

    TYPE_CHOICES = [
        ('call', 'Call'),
        ('callback', 'Callback'),
        ('meeting', 'Meeting'),
        ('site_visit', 'Site Visit'),
        ('follow_up', 'Follow-up'),
        ('email', 'Email'),
        ('todo', 'To-Do'),
    ]
    PRIORITY_CHOICES = [
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
        ('urgent', 'Urgent'),
    ]
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('in_progress', 'In Progress'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_tasks',
        db_index=True,
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True, default='')
    task_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='follow_up')
    due_at = models.DateTimeField()
    priority = models.CharField(max_length=10, choices=PRIORITY_CHOICES, default='medium')
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='pending')
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_crm_tasks',
    )
    assigned_employee = models.ForeignKey(
        'hr.Employee',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_crm_tasks',
    )
    lead = models.ForeignKey(
        'lead_ops.Lead',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='crm_tasks',
    )
    source_call_log = models.ForeignKey(
        'lead_ops.LeadCallLog',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='crm_tasks',
    )
    contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='tasks',
    )
    account = models.ForeignKey(
        'crm.Account',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='tasks',
    )
    deal = models.ForeignKey(
        'crm.Deal',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='tasks',
    )
    reminder_15m_sent = models.BooleanField(default=False)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['due_at', '-created_at']
        indexes = [
            models.Index(
                fields=['tenant', 'assigned_to', 'status', 'due_at'],
                name='idx_crm_task_agenda',
            ),
            models.Index(
                fields=['status', 'reminder_15m_sent', 'due_at'],
                condition=Q(status='pending', reminder_15m_sent=False),
                name='idx_crm_task_reminder_scan',
            ),
        ]

    def __str__(self):
        return self.title


class ActivityLog(models.Model):
    """360-degree chronological timeline entry for Leads, Contacts, Accounts, and Deals."""

    TYPE_CHOICES = [
        ('call', 'Call'),
        ('note', 'Note'),
        ('email', 'Email Template Logged'),
        ('whatsapp', 'WhatsApp'),
        ('stage_change', 'Stage Change'),
        ('task_done', 'Task Completed'),
        ('quote', 'Quote / Proposal'),
        ('invoice', 'Invoice / Payment'),
        ('file', 'File Attachment'),
        ('system', 'System'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_activities',
        db_index=True,
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='crm_actor_activities',
    )
    activity_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='note')
    subject = models.CharField(max_length=255)
    body = models.TextField(blank=True, default='')
    metadata = models.JSONField(default=dict, blank=True)
    is_pinned = models.BooleanField(default=False)
    lead = models.ForeignKey(
        'lead_ops.Lead',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='crm_activities',
    )
    contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='activities',
    )
    account = models.ForeignKey(
        'crm.Account',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='activities',
    )
    deal = models.ForeignKey(
        'crm.Deal',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='activities',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=['tenant', 'deal', '-created_at'],
                condition=Q(deal__isnull=False),
                name='idx_crm_act_deal',
            ),
            models.Index(
                fields=['tenant', 'contact', '-created_at'],
                condition=Q(contact__isnull=False),
                name='idx_crm_act_contact',
            ),
            models.Index(
                fields=['tenant', 'account', '-created_at'],
                condition=Q(account__isnull=False),
                name='idx_crm_act_account',
            ),
            models.Index(
                fields=['tenant', 'lead', '-created_at'],
                condition=Q(lead__isnull=False),
                name='idx_crm_act_lead',
            ),
        ]

    def __str__(self):
        return f"[{self.activity_type}] {self.subject}"


class CallScript(models.Model):
    """Guided cold-calling script and objection-handling cards."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_call_scripts',
        db_index=True,
    )
    name = models.CharField(max_length=150)
    campaign = models.ForeignKey(
        'lead_ops.LeadCampaign',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='call_scripts',
    )
    body = models.TextField()
    objections = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.name


class MessageTemplate(models.Model):
    """Reusable Email & WhatsApp templates with {{variable}} placeholders."""

    CHANNEL_CHOICES = [
        ('email', 'Email'),
        ('whatsapp', 'WhatsApp'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_message_templates',
        db_index=True,
    )
    channel = models.CharField(max_length=15, choices=CHANNEL_CHOICES)
    name = models.CharField(max_length=150)
    subject = models.CharField(max_length=255, blank=True, default='')
    body = models.TextField()
    variables_used = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['channel', 'name']

    def __str__(self):
        return f"[{self.channel}] {self.name}"


class WebForm(models.Model):
    """Public Web-to-Lead capture form and webhook endpoint configuration."""

    TARGET_CHOICES = [
        ('lead_campaign', 'Lead Campaign'),
        ('deal_pipeline', 'Deal Pipeline'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_web_forms',
        db_index=True,
    )
    name = models.CharField(max_length=150)
    slug = models.SlugField(max_length=100, unique=True)
    webhook_token = models.CharField(max_length=64, unique=True, default=generate_webhook_token)
    fields_config = models.JSONField(default=list, blank=True)
    target_type = models.CharField(max_length=20, choices=TARGET_CHOICES, default='lead_campaign')
    target_campaign = models.ForeignKey(
        'lead_ops.LeadCampaign',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='web_forms',
    )
    target_pipeline = models.ForeignKey(
        'crm.Pipeline',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='web_forms',
    )
    assign_to_group = models.ForeignKey(
        'lead_ops.EmployeeGroup',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='web_forms',
    )
    redirect_url = models.URLField(max_length=500, blank=True, default='')
    thank_you_message = models.CharField(
        max_length=500,
        default='Thank you! Our team will reach out shortly.',
    )
    show_branding = models.BooleanField(default=True)
    theme_config = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)
    submissions_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.name} ({self.slug})"


class ImportJob(models.Model):
    """Async bulk CSV/XLSX import tracker for Leads, Contacts, and Accounts."""

    TARGET_CHOICES = [
        ('lead', 'Lead'),
        ('contact', 'Contact'),
        ('account', 'Account'),
    ]
    STATUS_CHOICES = [
        ('queued', 'Queued'),
        ('processing', 'Processing'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_import_jobs',
        db_index=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_crm_imports',
    )
    target_entity = models.CharField(max_length=20, choices=TARGET_CHOICES, default='lead')
    campaign = models.ForeignKey(
        'lead_ops.LeadCampaign',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='crm_import_jobs',
    )
    file_url = models.URLField(max_length=500)
    column_mapping = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='queued')
    total_rows = models.PositiveIntegerField(default=0)
    imported_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(default=0)
    error_count = models.PositiveIntegerField(default=0)
    error_report_url = models.URLField(max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"ImportJob({self.target_entity}, {self.status})"
