import uuid

from django.conf import settings
from django.db import models


DEFAULT_STAGE_NAMES = [
    'Discovery/Follow-up',
    'Proposal/Demo',
    'Negotiation/Docs',
    'Closed/Completed',
]


class EmployeeGroup(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='lead_ops_groups',
    )
    department = models.ForeignKey(
        'hr.Department',
        on_delete=models.CASCADE,
        related_name='lead_ops_groups',
    )
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True, default='')
    is_active = models.BooleanField(default=True)
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='managed_lead_groups',
    )
    coordinator = models.ForeignKey(
        'hr.Employee',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='coordinated_lead_groups',
    )
    members = models.ManyToManyField(
        'hr.Employee',
        blank=True,
        related_name='lead_groups',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_lead_groups',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('tenant', 'name')
        ordering = ['-created_at']

    def __str__(self):
        return self.name


class LeadCampaign(models.Model):
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('active', 'Active'),
        ('paused', 'Paused'),
        ('completed', 'Completed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='lead_campaigns',
    )
    group = models.ForeignKey(
        EmployeeGroup,
        on_delete=models.CASCADE,
        related_name='campaigns',
    )
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    target_cold_calls = models.PositiveIntegerField(default=150)
    target_approvals = models.PositiveIntegerField(default=25)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_lead_campaigns',
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='updated_lead_campaigns',
    )
    locked_by_manager = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.name


class CampaignStageTemplate(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='lead_stage_templates',
    )
    campaign = models.ForeignKey(
        LeadCampaign,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='stage_templates',
    )
    group = models.ForeignKey(
        EmployeeGroup,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='stage_templates',
    )
    name = models.CharField(max_length=120)
    order = models.PositiveIntegerField(default=1)
    is_required = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'created_at']

    def __str__(self):
        return f"{self.order}. {self.name}"


class LeadImportBatch(models.Model):
    DUPLICATE_POLICIES = [
        ('skip', 'Skip Duplicates'),
        ('update', 'Update Existing'),
        ('allow', 'Allow Duplicates'),
    ]
    STATUS_CHOICES = [
        ('committed', 'Committed'),
        ('rolled_back', 'Rolled Back'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='lead_import_batches',
    )
    campaign = models.ForeignKey(
        LeadCampaign,
        on_delete=models.CASCADE,
        related_name='import_batches',
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='uploaded_lead_batches',
    )
    file_name = models.CharField(max_length=255, blank=True, default='')
    duplicate_policy = models.CharField(max_length=20, choices=DUPLICATE_POLICIES, default='skip')
    total_rows = models.PositiveIntegerField(default=0)
    created_count = models.PositiveIntegerField(default=0)
    updated_count = models.PositiveIntegerField(default=0)
    skipped_duplicates = models.PositiveIntegerField(default=0)
    error_count = models.PositiveIntegerField(default=0)
    error_rows_json = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='committed')
    created_at = models.DateTimeField(auto_now_add=True)
    rolled_back_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Batch {self.id} ({self.created_count} created)"


class Lead(models.Model):
    STATUS_CHOICES = [
        ('new', 'New'),
        ('cold_call_assigned', 'Cold Call Assigned'),
        ('called', 'Called'),
        ('pending_approval', 'Pending Approval'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('in_stages', 'In Stages'),
        ('completed', 'Completed'),
        ('dropped', 'Dropped'),
    ]

    OUTCOME_CHOICES = [
        ('no_answer', 'No Answer'),
        ('callback', 'Callback'),
        ('not_interested', 'Not Interested'),
        ('interested', 'Interested'),
        ('wrong_number', 'Wrong Number'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='lead_ops_leads',
    )
    campaign = models.ForeignKey(
        LeadCampaign,
        on_delete=models.CASCADE,
        related_name='leads',
    )
    import_batch = models.ForeignKey(
        LeadImportBatch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='leads',
    )
    name = models.CharField(max_length=255)
    phone = models.CharField(max_length=50, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    company = models.CharField(max_length=255, blank=True, default='')
    source = models.CharField(max_length=100, blank=True, default='')
    metadata = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='new')
    latest_call_outcome = models.CharField(
        max_length=30,
        choices=OUTCOME_CHOICES,
        blank=True,
        default='',
    )
    call_notes = models.TextField(blank=True, default='')
    called_at = models.DateTimeField(null=True, blank=True)
    called_by = models.ForeignKey(
        'hr.Employee',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='called_leads',
    )
    assigned_caller = models.ForeignKey(
        'hr.Employee',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_call_leads',
    )
    assigned_closer = models.ForeignKey(
        'hr.Employee',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_stage_leads',
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_leads',
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_leads',
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='updated_leads',
    )
    locked_by_manager = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.name} ({self.status})"


class LeadCallLog(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='lead_call_logs',
    )
    lead = models.ForeignKey(
        Lead,
        on_delete=models.CASCADE,
        related_name='call_logs',
    )
    caller = models.ForeignKey(
        'hr.Employee',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='lead_call_logs',
    )
    outcome = models.CharField(max_length=30, choices=Lead.OUTCOME_CHOICES)
    notes = models.TextField(blank=True, default='')
    called_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-called_at']

    def __str__(self):
        return f"{self.lead.name} - {self.outcome}"


class LeadStageProgress(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('in_progress', 'In Progress'),
        ('completed', 'Completed'),
        ('skipped', 'Skipped'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='lead_stage_progress',
    )
    lead = models.ForeignKey(
        Lead,
        on_delete=models.CASCADE,
        related_name='stages',
    )
    stage_template = models.ForeignKey(
        CampaignStageTemplate,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='lead_progress',
    )
    stage_name = models.CharField(max_length=120)
    order = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    notes = models.TextField(blank=True, default='')
    completed_by = models.ForeignKey(
        'hr.Employee',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='completed_lead_stages',
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    locked_by_manager = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'created_at']

    def __str__(self):
        return f"{self.lead.name} - {self.stage_name} ({self.status})"


class GroupActivityLog(models.Model):
    ACTOR_ROLE_CHOICES = [
        ('admin', 'Admin'),
        ('hr', 'HR'),
        ('manager', 'Manager'),
        ('coordinator', 'Coordinator'),
        ('employee', 'Employee'),
    ]

    ACTION_CHOICES = [
        ('coordinator_assigned', 'Coordinator Assigned'),
        ('leads_imported', 'Leads Imported'),
        ('lead_assigned', 'Lead Assigned'),
        ('call_logged', 'Call Logged'),
        ('lead_approved', 'Lead Approved'),
        ('stage_updated', 'Stage Updated'),
        ('manager_override', 'Manager Override'),
        ('lock_toggled', 'Lock Toggled'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='lead_group_activity_logs',
    )
    group = models.ForeignKey(
        EmployeeGroup,
        on_delete=models.CASCADE,
        related_name='activity_logs',
    )
    campaign = models.ForeignKey(
        LeadCampaign,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='activity_logs',
    )
    lead = models.ForeignKey(
        Lead,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='activity_logs',
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='lead_ops_activity_logs',
    )
    actor_role = models.CharField(max_length=20, choices=ACTOR_ROLE_CHOICES)
    action = models.CharField(max_length=40, choices=ACTION_CHOICES)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.group.name} - {self.action} ({self.actor_role})"
