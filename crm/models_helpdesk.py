import secrets
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from crm.meta_crypto import decrypt_meta_token, encrypt_meta_token


def generate_widget_key() -> str:
    return secrets.token_urlsafe(24)


class ChannelAccount(models.Model):
    """Connected communication channel for the 2-way Unified Inbox."""

    CHANNEL_CHOICES = [
        ('email', 'Email (BYO SMTP/ESP)'),
        ('whatsapp', 'WhatsApp Business Cloud'),
        ('instagram', 'Instagram DM'),
        ('messenger', 'Facebook Messenger'),
        ('live_chat', 'Web Live Chat Widget'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_channel_accounts',
    )
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES)
    name = models.CharField(max_length=120)
    identifier = models.CharField(max_length=200, blank=True, default='')
    widget_key = models.CharField(max_length=64, unique=True, default=generate_widget_key)
    is_active = models.BooleanField(default=True)
    credentials_encrypted = models.TextField(blank=True, default='')
    config_json = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['channel', 'name']

    def set_credentials(self, raw_json: str) -> None:
        self.credentials_encrypted = encrypt_meta_token(raw_json) if raw_json else ''

    def get_credentials(self) -> str:
        return decrypt_meta_token(self.credentials_encrypted) if self.credentials_encrypted else ''

    def __str__(self):
        return f"{self.get_channel_display()}: {self.name}"


class Conversation(models.Model):
    """Unified omnichannel conversation thread linked to a Contact (and optional Deal/Ticket)."""

    STATUS_CHOICES = [
        ('open', 'Open'),
        ('snoozed', 'Snoozed'),
        ('closed', 'Closed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_conversations',
        db_index=True,
    )
    channel_account = models.ForeignKey(
        ChannelAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='conversations',
    )
    channel = models.CharField(max_length=20, choices=ChannelAccount.CHANNEL_CHOICES, default='live_chat')
    external_thread_id = models.CharField(max_length=200, blank=True, default='', db_index=True)
    contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='conversations',
    )
    deal = models.ForeignKey(
        'crm.Deal',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='conversations',
    )
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_crm_conversations',
    )
    subject = models.CharField(max_length=255, blank=True, default='')
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='open')
    unread_count = models.PositiveIntegerField(default=0)
    last_message_preview = models.CharField(max_length=255, blank=True, default='')
    last_message_at = models.DateTimeField(default=timezone.now, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-last_message_at']
        indexes = [
            models.Index(
                fields=['tenant', 'status', '-last_message_at'],
                name='idx_crm_conv_inbox',
            ),
        ]

    def __str__(self):
        return f"Conv({self.channel}, {self.subject or self.id})"


class Message(models.Model):
    """Single inbound or outbound message inside a Conversation."""

    DIRECTION_CHOICES = [
        ('inbound', 'Inbound'),
        ('outbound', 'Outbound'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_messages',
    )
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name='messages',
    )
    sender_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sent_crm_messages',
    )
    direction = models.CharField(max_length=10, choices=DIRECTION_CHOICES, default='inbound')
    body = models.TextField()
    attachments_json = models.JSONField(default=list, blank=True)
    external_message_id = models.CharField(max_length=200, blank=True, default='', db_index=True)
    delivery_status = models.CharField(max_length=20, default='sent')
    sent_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['sent_at']
        constraints = [
            models.UniqueConstraint(
                fields=['conversation', 'external_message_id'],
                condition=~models.Q(external_message_id=''),
                name='uniq_crm_msg_ext_id',
            ),
        ]

    def __str__(self):
        return f"Msg({self.direction}, {self.conversation_id})"


class SLAPolicy(models.Model):
    """Priority-based SLA target times for Helpdesk Tickets."""

    PRIORITY_CHOICES = [
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
        ('urgent', 'Urgent'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_sla_policies',
    )
    name = models.CharField(max_length=120)
    priority = models.CharField(max_length=10, choices=PRIORITY_CHOICES, default='medium')
    first_response_minutes = models.PositiveIntegerField(default=60)
    resolution_minutes = models.PositiveIntegerField(default=1440)
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['priority', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'priority'],
                name='uniq_crm_sla_tenant_priority',
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.priority})"


class Ticket(models.Model):
    """Support Ticket linked to Accounts, Contacts, Conversations, and SLA deadlines."""

    STATUS_CHOICES = [
        ('open', 'Open'),
        ('pending', 'Pending Customer'),
        ('resolved', 'Resolved'),
        ('closed', 'Closed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_tickets',
        db_index=True,
    )
    ticket_number = models.CharField(max_length=30)
    account = models.ForeignKey(
        'crm.Account',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tickets',
    )
    contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tickets',
    )
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tickets',
    )
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_crm_tickets',
    )
    subject = models.CharField(max_length=255)
    description = models.TextField(blank=True, default='')
    priority = models.CharField(
        max_length=10,
        choices=SLAPolicy.PRIORITY_CHOICES,
        default='medium',
    )
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='open')
    first_response_due_at = models.DateTimeField(null=True, blank=True)
    resolution_due_at = models.DateTimeField(null=True, blank=True)
    first_responded_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    sla_breached = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'ticket_number'],
                name='uniq_crm_ticket_number',
            ),
        ]
        indexes = [
            models.Index(
                fields=['tenant', 'status', 'priority'],
                name='idx_crm_ticket_queue',
            ),
        ]

    def __str__(self):
        return f"{self.ticket_number}: {self.subject}"


class TicketComment(models.Model):
    """Reply or internal staff-only note inside a Helpdesk Ticket."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_ticket_comments',
    )
    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        related_name='comments',
    )
    author_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='authored_crm_ticket_comments',
    )
    author_contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='crm_ticket_comments',
    )
    body = models.TextField()
    is_internal = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Comment({self.ticket_id}, internal={self.is_internal})"


class KBArticle(models.Model):
    """Knowledge Base article searchable in Helpdesk and optionally in the Client Portal."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_kb_articles',
    )
    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=120)
    category = models.CharField(max_length=100, default='General')
    body = models.TextField()
    is_public = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='authored_crm_kb_articles',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['category', 'title']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'slug'],
                name='uniq_crm_kb_slug',
            ),
        ]

    def __str__(self):
        return self.title
