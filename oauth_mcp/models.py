import hashlib
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone


MCP_SCOPES = {
    'billing:read': 'Read invoices, quotations, payments, and GST summaries',
    'billing:write': 'Create/finalize invoices, quotations, and record payments',
    'crm:read': 'Search and view CRM leads and follow-ups',
    'crm:write': 'Create/update CRM leads, stages, and log activities',
    'inventory:read': 'Search products, stock levels, and low-stock alerts',
    'inventory:write': 'Create products and adjust stock levels',
    'ledger:read': 'View trial balance, party ledgers, bank txns, and P&L',
    'ledger:write': 'Create draft journal entries',
    'analytics:read': 'Read business snapshots, aging, and profitability metrics',
    'reports:read': 'Generate report export links',
    'hr:read': 'View employees, attendance summaries, and payroll status',
    'hr:write': 'Manage HR attendance and employee updates',
}

ALL_SCOPES = tuple(MCP_SCOPES.keys())
DEFAULT_OAUTH_SCOPES = [
    'billing:read', 'billing:write',
    'crm:read', 'crm:write',
    'inventory:read',
    'ledger:read',
    'analytics:read',
    'reports:read',
]


def hash_secret(raw: str) -> str:
    """Return SHA-256 hex digest of a secret token or client secret."""
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def generate_token(prefix: str) -> tuple[str, str, str]:
    """Return (raw_token, prefix_for_display, sha256_hash)."""
    raw = f"{prefix}{secrets.token_urlsafe(32)}"
    return raw, raw[:14], hash_secret(raw)


class OAuthClient(models.Model):
    """Registered OAuth 2.1 client (via RFC 7591 DCR or CIMD reference)."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client_id = models.CharField(max_length=128, unique=True, db_index=True)
    client_secret_hash = models.CharField(max_length=64, blank=True, default='')
    client_name = models.CharField(max_length=150)
    redirect_uris = models.JSONField(default=list)
    is_public = models.BooleanField(default=True)
    token_endpoint_auth_method = models.CharField(max_length=40, default='none')
    is_cimd = models.BooleanField(default=False, help_text='Client ID Metadata Document client')
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.client_id:
            self.client_id = f"cv_client_{secrets.token_urlsafe(16)}"
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.client_name} ({self.client_id})"


class OAuthAuthorizationCode(models.Model):
    """Short-lived authorization code bound to PKCE S256 and RFC 8707 resource."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code_hash = models.CharField(max_length=64, unique=True, db_index=True)
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE, related_name='auth_codes')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='mcp_auth_codes')
    redirect_uri = models.URLField(max_length=500)
    scopes = models.JSONField(default=list)
    code_challenge = models.CharField(max_length=128)
    code_challenge_method = models.CharField(max_length=10, default='S256')
    resource = models.URLField(max_length=500)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def is_valid(self) -> bool:
        return self.used_at is None and timezone.now() < self.expires_at


class ScopedAccessToken(models.Model):
    """Hashed OAuth 2.1 access token or scoped personal API key for MCP clients."""
    TOKEN_TYPE_CHOICES = [
        ('oauth', 'OAuth 2.1 Access Token'),
        ('api_key', 'Scoped API Key'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='mcp_tokens')
    client = models.ForeignKey(OAuthClient, on_delete=models.SET_NULL, null=True, blank=True, related_name='tokens')
    token_type = models.CharField(max_length=20, choices=TOKEN_TYPE_CHOICES, default='oauth')
    name = models.CharField(max_length=120, help_text='Human label, e.g. ChatGPT Connector or Claude Desktop')
    token_prefix = models.CharField(max_length=24, db_index=True)
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    scopes = models.JSONField(default=list)
    resource = models.URLField(max_length=500, blank=True, default='')
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    @property
    def is_active(self) -> bool:
        if self.revoked_at is not None:
            return False
        if self.expires_at is not None and timezone.now() >= self.expires_at:
            return False
        return True

    def has_scope(self, scope: str) -> bool:
        return scope in (self.scopes or []) or '*' in (self.scopes or [])

    def __str__(self):
        return f"{self.name} [{self.token_prefix}...] ({self.user})"


class OAuthRefreshToken(models.Model):
    """Rotating refresh token bound to an OAuth client and resource."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE, related_name='refresh_tokens')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='mcp_refresh_tokens')
    access_token = models.ForeignKey(ScopedAccessToken, on_delete=models.CASCADE, related_name='refresh_tokens')
    scopes = models.JSONField(default=list)
    resource = models.URLField(max_length=500)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None and timezone.now() < self.expires_at


class MCPToolCallLog(models.Model):
    """Audit trail for every tool call executed through the remote MCP server."""
    STATUS_CHOICES = [
        ('success', 'Success'),
        ('error', 'Error'),
        ('denied', 'Denied'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='mcp_tool_logs')
    token = models.ForeignKey(ScopedAccessToken, on_delete=models.SET_NULL, null=True, blank=True, related_name='tool_logs')
    client_name = models.CharField(max_length=120, blank=True, default='')
    tool_name = models.CharField(max_length=120, db_index=True)
    idempotency_key = models.CharField(max_length=120, blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='success')
    duration_ms = models.PositiveIntegerField(default=0)
    error_summary = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


def default_code_expiry():
    return timezone.now() + timedelta(minutes=10)


def default_access_token_expiry():
    return timezone.now() + timedelta(hours=1)


def default_refresh_token_expiry():
    return timezone.now() + timedelta(days=30)
