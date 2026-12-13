from django.conf import settings
from django.utils import timezone
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed

from .models import ScopedAccessToken, hash_secret


class ScopedTokenAuthentication(BaseAuthentication):
    """
    Authenticates Bearer tokens issued for remote MCP clients (cv_mcp_...)
    and scoped personal API keys (cv_pat_...).
    Leaves standard JWT tokens untouched so CachedJWTAuthentication handles them.
    """

    def authenticate(self, request):
        auth_header = request.headers.get('Authorization', '')
        if not auth_header.startswith('Bearer '):
            return None

        raw_token = auth_header[7:].strip()
        if not (raw_token.startswith('cv_mcp_') or raw_token.startswith('cv_pat_')):
            return None

        token_hash = hash_secret(raw_token)
        try:
            token_obj = ScopedAccessToken.objects.select_related('user', 'client').get(
                token_hash=token_hash
            )
        except ScopedAccessToken.DoesNotExist:
            raise AuthenticationFailed('Invalid MCP access token or API key.')

        if not token_obj.is_active:
            raise AuthenticationFailed('MCP access token or API key is expired or revoked.')

        # RFC 8707 audience / resource check when configured
        expected_resource = getattr(settings, 'MCP_RESOURCE_URI', '').rstrip('/')
        if expected_resource and token_obj.resource:
            if token_obj.resource.rstrip('/') != expected_resource:
                raise AuthenticationFailed('Token audience does not match this resource.')

        # Lightweight last_used_at update (skip if updated in the last 60s)
        now = timezone.now()
        if not token_obj.last_used_at or (now - token_obj.last_used_at).total_seconds() > 60:
            token_obj.last_used_at = now
            token_obj.save(update_fields=['last_used_at'])

        # Attach MCP metadata for downstream scope/audit checks
        request.mcp_token = token_obj
        request.mcp_scopes = list(token_obj.scopes or [])
        request.mcp_client_name = token_obj.client.client_name if token_obj.client else token_obj.name
        return (token_obj.user, token_obj)

    def authenticate_header(self, request):
        metadata_url = getattr(
            settings,
            'MCP_PROTECTED_RESOURCE_METADATA_URL',
            'https://api.cenvora.co.in/.well-known/oauth-protected-resource',
        )
        return f'Bearer resource_metadata="{metadata_url}"'
