import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q


class MetaAdConnection(models.Model):
    """Stores a tenant's connected Meta Page and optional Ad Account for Lead Ads & Insights."""

    TARGET_CHOICES = [
        ('lead_campaign', 'Lead Campaign'),
        ('deal_pipeline', 'Deal Pipeline'),
    ]
    ASSIGNMENT_MODE_CHOICES = [
        ('round_robin', 'Round Robin Group'),
        ('specific_rep', 'Specific Rep'),
        ('unassigned', 'Unassigned'),
    ]
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('token_expired', 'Token Expired'),
        ('disconnected', 'Disconnected'),
        ('error', 'Error'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_meta_connections',
        db_index=True,
    )
    connected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_meta_connections',
    )
    meta_user_id = models.CharField(max_length=64, blank=True, default='')
    meta_user_name = models.CharField(max_length=150, blank=True, default='')
    meta_user_email = models.EmailField(blank=True, default='')
    page_id = models.CharField(max_length=64)
    page_name = models.CharField(max_length=200, blank=True, default='')
    ad_account_id = models.CharField(max_length=64, blank=True, default='')
    ad_account_name = models.CharField(max_length=200, blank=True, default='')

    # Encrypted at rest via Fernet (never exposed via serializers).
    encrypted_page_token = models.TextField(blank=True, default='')
    encrypted_user_token = models.TextField(blank=True, default='')
    token_expires_at = models.DateTimeField(null=True, blank=True)

    webhook_subscribed = models.BooleanField(default=False)
    target_type = models.CharField(max_length=20, choices=TARGET_CHOICES, default='lead_campaign')
    target_campaign = models.ForeignKey(
        'lead_ops.LeadCampaign',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='meta_ad_connections',
    )
    target_pipeline = models.ForeignKey(
        'crm.Pipeline',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='meta_ad_connections',
    )
    assign_to_group = models.ForeignKey(
        'lead_ops.EmployeeGroup',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='meta_ad_connections',
    )
    assignment_mode = models.CharField(
        max_length=20,
        choices=ASSIGNMENT_MODE_CHOICES,
        default='round_robin',
    )
    assign_to_employee = models.ForeignKey(
        'hr.Employee',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='meta_ad_connections',
    )
    dataset_pixel_id = models.CharField(max_length=64, blank=True, default='')
    max_daily_budget = models.DecimalField(max_digits=12, decimal_places=2, default=10000)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    last_error = models.TextField(blank=True, default='')
    last_lead_at = models.DateTimeField(null=True, blank=True)
    last_insights_sync_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'page_id'],
                name='uniq_meta_conn_tenant_page',
            ),
        ]
        indexes = [
            models.Index(fields=['page_id', 'status'], name='idx_meta_conn_page_status'),
        ]

    def __str__(self):
        return f"MetaAdConnection({self.page_name or self.page_id}, {self.status})"


class MetaLeadWebhookEvent(models.Model):
    """Durable inbox and dead-letter log for incoming Meta leadgen webhook events."""

    STATUS_CHOICES = [
        ('received', 'Received'),
        ('processing', 'Processing'),
        ('processed', 'Processed'),
        ('duplicate', 'Duplicate'),
        ('failed', 'Failed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='crm_meta_webhook_events',
    )
    connection = models.ForeignKey(
        MetaAdConnection,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='webhook_events',
    )
    page_id = models.CharField(max_length=64, db_index=True)
    leadgen_id = models.CharField(max_length=64)
    form_id = models.CharField(max_length=64, blank=True, default='')
    ad_id = models.CharField(max_length=64, blank=True, default='')
    campaign_id = models.CharField(max_length=64, blank=True, default='')
    raw_payload = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='received')
    attempts = models.PositiveSmallIntegerField(default=0)
    error_message = models.TextField(blank=True, default='')
    created_lead = models.ForeignKey(
        'lead_ops.Lead',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='meta_webhook_events',
    )
    created_deal = models.ForeignKey(
        'crm.Deal',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='meta_webhook_events',
    )
    created_contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='meta_webhook_events',
    )
    processed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['page_id', 'leadgen_id'],
                name='uniq_meta_webhook_page_leadgen',
            ),
        ]
        indexes = [
            models.Index(
                fields=['status', 'created_at'],
                condition=Q(status__in=['received', 'failed']),
                name='idx_meta_evt_retry_queue',
            ),
        ]

    def __str__(self):
        return f"MetaLeadWebhookEvent({self.page_id}:{self.leadgen_id}, {self.status})"


class MetaAdInsightDaily(models.Model):
    """Daily aggregated spend, impressions, clicks, and lead count per Meta campaign."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_meta_insights',
    )
    connection = models.ForeignKey(
        MetaAdConnection,
        on_delete=models.CASCADE,
        related_name='daily_insights',
    )
    date = models.DateField()
    meta_campaign_id = models.CharField(max_length=64)
    meta_campaign_name = models.CharField(max_length=255, blank=True, default='')
    currency = models.CharField(max_length=8, default='INR')
    spend = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    impressions = models.PositiveBigIntegerField(default=0)
    clicks = models.PositiveBigIntegerField(default=0)
    leads_count = models.PositiveIntegerField(default=0)
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-date', 'meta_campaign_name']
        constraints = [
            models.UniqueConstraint(
                fields=['connection', 'date', 'meta_campaign_id'],
                name='uniq_meta_insight_day_campaign',
            ),
        ]
        indexes = [
            models.Index(fields=['tenant', 'date'], name='idx_meta_insight_tenant_date'),
        ]

    def __str__(self):
        return f"MetaAdInsightDaily({self.meta_campaign_name or self.meta_campaign_id} @ {self.date})"


class MetaLeadFormMapping(models.Model):
    """Maps an individual Meta Instant Lead Form to its own CRM campaign, pipeline, or group."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_meta_form_mappings',
    )
    connection = models.ForeignKey(
        MetaAdConnection,
        on_delete=models.CASCADE,
        related_name='form_mappings',
    )
    meta_form_id = models.CharField(max_length=64)
    meta_form_name = models.CharField(max_length=255, blank=True, default='')
    meta_form_status = models.CharField(max_length=32, blank=True, default='ACTIVE')
    target_type = models.CharField(
        max_length=20,
        choices=MetaAdConnection.TARGET_CHOICES,
        default='lead_campaign',
    )
    target_campaign = models.ForeignKey(
        'lead_ops.LeadCampaign',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='meta_form_mappings',
    )
    target_pipeline = models.ForeignKey(
        'crm.Pipeline',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='meta_form_mappings',
    )
    assign_to_group = models.ForeignKey(
        'lead_ops.EmployeeGroup',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='meta_form_mappings',
    )
    assignment_mode = models.CharField(
        max_length=20,
        choices=MetaAdConnection.ASSIGNMENT_MODE_CHOICES,
        default='round_robin',
    )
    assign_to_employee = models.ForeignKey(
        'hr.Employee',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='meta_form_mappings',
    )
    is_active = models.BooleanField(default=True)
    leads_captured = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['meta_form_name', 'meta_form_id']
        constraints = [
            models.UniqueConstraint(
                fields=['connection', 'meta_form_id'],
                name='uniq_meta_form_mapping',
            ),
        ]

    def __str__(self):
        return f"MetaLeadFormMapping({self.meta_form_name or self.meta_form_id})"


class MetaConversionEvent(models.Model):
    """Durable outbox and delivery audit log for Meta Conversions API (CAPI) events."""

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('sent', 'Sent'),
        ('failed', 'Failed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_meta_conversion_events',
    )
    connection = models.ForeignKey(
        MetaAdConnection,
        on_delete=models.CASCADE,
        related_name='conversion_events',
    )
    deal = models.ForeignKey(
        'crm.Deal',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='meta_conversion_events',
    )
    stage_name = models.CharField(max_length=100)
    meta_event_name = models.CharField(max_length=64)
    event_id = models.CharField(max_length=128, unique=True)
    value = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    currency = models.CharField(max_length=8, default='INR')
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='pending')
    attempts = models.PositiveSmallIntegerField(default=0)
    response_trace_id = models.CharField(max_length=128, blank=True, default='')
    error_message = models.TextField(blank=True, default='')
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=['status', 'created_at'],
                condition=Q(status__in=['pending', 'failed']),
                name='idx_meta_capi_retry',
            ),
        ]

    def __str__(self):
        return f"MetaConversionEvent({self.meta_event_name}:{self.stage_name}, {self.status})"


class MetaCustomAudience(models.Model):
    """Stage-synced Meta Custom Audience used for real-time retargeting & exclusion."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_meta_custom_audiences',
    )
    connection = models.ForeignKey(
        MetaAdConnection,
        on_delete=models.CASCADE,
        related_name='custom_audiences',
    )
    stage_key = models.CharField(max_length=64)
    audience_name = models.CharField(max_length=255)
    meta_audience_id = models.CharField(max_length=64)
    member_count_est = models.PositiveIntegerField(default=0)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['audience_name']
        constraints = [
            models.UniqueConstraint(
                fields=['connection', 'stage_key'],
                name='uniq_meta_audience_conn_stage',
            ),
        ]

    def __str__(self):
        return f"MetaCustomAudience({self.audience_name}, {self.meta_audience_id})"


class MetaManagedCampaign(models.Model):
    """Tracks Meta Ad Campaigns created & managed directly inside Cenvora CRM."""

    GOAL_CHOICES = [
        ('leads', 'Get Phone/Form Leads'),
        ('traffic', 'Send People to Website'),
        ('whatsapp', 'Get WhatsApp Messages'),
    ]
    STATUS_CHOICES = [
        ('PAUSED', 'Paused'),
        ('ACTIVE', 'Active'),
        ('FAILED', 'Failed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_meta_managed_campaigns',
    )
    connection = models.ForeignKey(
        MetaAdConnection,
        on_delete=models.CASCADE,
        related_name='managed_campaigns',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_meta_campaigns',
    )
    idempotency_key = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=255)
    goal = models.CharField(max_length=20, choices=GOAL_CHOICES, default='leads')
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='PAUSED')
    daily_budget = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=8, default='INR')
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    meta_campaign_id = models.CharField(max_length=64, blank=True, default='', db_index=True)
    meta_adset_id = models.CharField(max_length=64, blank=True, default='')
    meta_creative_id = models.CharField(max_length=64, blank=True, default='')
    meta_ad_id = models.CharField(max_length=64, blank=True, default='')
    meta_form_id = models.CharField(max_length=64, blank=True, default='')
    budget_mode = models.CharField(max_length=8, default='ABO')
    special_ad_categories = models.JSONField(default=list, blank=True)
    adsets_tree = models.JSONField(default=list, blank=True)
    targeting_summary = models.JSONField(default=dict, blank=True)
    creative_preview = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'status', '-created_at'], name='idx_meta_mgd_cmp_tenant'),
        ]

    def __str__(self):
        return f"MetaManagedCampaign({self.name}, {self.status})"


class MetaAdMediaAsset(models.Model):
    """Reusable uploaded image or video creative asset stored for a Meta Ad Account."""

    MEDIA_TYPES = [
        ('image', 'Image'),
        ('video', 'Video'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_meta_media_assets',
    )
    connection = models.ForeignKey(
        MetaAdConnection,
        on_delete=models.CASCADE,
        related_name='media_assets',
    )
    media_type = models.CharField(max_length=10, choices=MEDIA_TYPES, default='image')
    filename = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=100, blank=True, default='')
    file_size = models.PositiveBigIntegerField(default=0)
    meta_image_hash = models.CharField(max_length=128, blank=True, default='')
    meta_video_id = models.CharField(max_length=64, blank=True, default='')
    thumbnail_url = models.URLField(max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"MetaAdMediaAsset({self.media_type}:{self.filename})"


class MetaAutomationRule(models.Model):
    """Automated spend-protection or scaling rule evaluated periodically against Meta Insights."""

    METRIC_CHOICES = [
        ('cpl', 'Cost Per Lead (INR)'),
        ('spend', 'Daily Spend (INR)'),
        ('ctr', 'CTR (%)'),
        ('roas', 'ROAS (x)'),
    ]
    OPERATOR_CHOICES = [
        ('gt', 'Greater Than'),
        ('lt', 'Less Than'),
    ]
    ACTION_CHOICES = [
        ('pause_adset', 'Pause Ad Set / Campaign'),
        ('notify_only', 'Log Alert Only'),
        ('boost_budget_20', 'Increase Daily Budget +20%'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_meta_automation_rules',
    )
    connection = models.ForeignKey(
        MetaAdConnection,
        on_delete=models.CASCADE,
        related_name='automation_rules',
    )
    name = models.CharField(max_length=200)
    metric = models.CharField(max_length=15, choices=METRIC_CHOICES, default='cpl')
    operator = models.CharField(max_length=5, choices=OPERATOR_CHOICES, default='gt')
    threshold = models.DecimalField(max_digits=12, decimal_places=2)
    min_spend_guard = models.DecimalField(max_digits=12, decimal_places=2, default=500)
    action_type = models.CharField(max_length=20, choices=ACTION_CHOICES, default='pause_adset')
    is_active = models.BooleanField(default=True)
    last_triggered_at = models.DateTimeField(null=True, blank=True)
    trigger_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"MetaAutomationRule({self.name}, {self.metric} {self.operator} {self.threshold})"

