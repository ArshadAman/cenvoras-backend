import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import socket
import urllib.request
from datetime import timedelta
from urllib.parse import urlencode, urlparse

from django.conf import settings
from django.db import transaction
from django.http import HttpResponseRedirect, JsonResponse
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import (
    ALL_SCOPES,
    DEFAULT_OAUTH_SCOPES,
    MCP_SCOPES,
    MCPToolCallLog,
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthRefreshToken,
    ScopedAccessToken,
    default_access_token_expiry,
    default_code_expiry,
    default_refresh_token_expiry,
    generate_token,
    hash_secret,
)
from .permissions import user_has_mcp_plan
from .serializers import (
    CreateScopedApiKeySerializer,
    MCPToolCallLogSerializer,
    ScopeCatalogSerializer,
    ScopedTokenSerializer,
)


def _public_base_url(request) -> str:
    configured = getattr(settings, 'CENVORA_PUBLIC_API_URL', '').rstrip('/')
    if configured:
        return configured
    scheme = 'https' if request.is_secure() else request.scheme
    return f"{scheme}://{request.get_host()}"


def _frontend_base_url() -> str:
    return getattr(settings, 'CENVORA_FRONTEND_URL', 'https://cenvora.co.in').rstrip('/')


def _canonical_resource(request) -> str:
    configured = getattr(settings, 'MCP_RESOURCE_URI', '').rstrip('/')
    if configured:
        return configured
    return f"{_public_base_url(request)}/mcp"


def _is_safe_cimd_url(url: str) -> bool:
    """Allow HTTPS client metadata URLs pointing to public hosts only (SSRF guard)."""
    try:
        parsed = urlparse(url)
        if parsed.scheme != 'https' or not parsed.hostname:
            return False
        infos = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


def _resolve_oauth_client(client_id: str) -> OAuthClient | None:
    """Lookup registered OAuthClient, or fetch & cache a Client ID Metadata Document (CIMD)."""
    existing = OAuthClient.objects.filter(client_id=client_id).first()
    if existing:
        return existing
    if not (client_id.startswith('https://') and _is_safe_cimd_url(client_id)):
        return None
    try:
        req = urllib.request.Request(client_id, headers={'Accept': 'application/json'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status != 200:
                return None
            meta = json.loads(resp.read().decode('utf-8'))
    except Exception:
        return None

    redirect_uris = meta.get('redirect_uris') or []
    if not isinstance(redirect_uris, list) or not redirect_uris:
        return None
    client_name = str(meta.get('client_name') or urlparse(client_id).hostname or 'MCP Client')[:150]
    auth_method = str(meta.get('token_endpoint_auth_method') or 'none')

    client, _ = OAuthClient.objects.update_or_create(
        client_id=client_id,
        defaults={
            'client_name': client_name,
            'redirect_uris': [str(u) for u in redirect_uris],
            'is_public': auth_method == 'none',
            'token_endpoint_auth_method': auth_method,
            'is_cimd': True,
        },
    )
    return client


def _is_valid_redirect_uri(uri: str) -> bool:
    try:
        parsed = urlparse(uri)
    except Exception:
        return False
    if parsed.scheme == 'https' and parsed.netloc:
        return True
    if parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1', '::1'):
        return True
    return False


def _redirect_uri_matches(redirect_uri: str, registered_uris: list[str]) -> bool:
    """
    Exact match for normal HTTPS redirect URIs.
    Per RFC 8252 Section 7.3, loopback HTTP URIs (127.0.0.1, ::1, localhost)
    match on scheme + hostname + path regardless of ephemeral port.
    """
    if redirect_uri in (registered_uris or []):
        return True
    try:
        req = urlparse(redirect_uri)
    except Exception:
        return False
    if req.scheme != 'http' or req.hostname not in ('localhost', '127.0.0.1', '::1'):
        return False
    for reg_uri in registered_uris or []:
        try:
            reg = urlparse(reg_uri)
        except Exception:
            continue
        if (
            reg.scheme == 'http'
            and reg.hostname == req.hostname
            and reg.path == req.path
        ):
            return True
    return False


def _verify_pkce_s256(code_verifier: str, expected_challenge: str) -> bool:
    if not code_verifier or not expected_challenge:
        return False
    digest = hashlib.sha256(code_verifier.encode('ascii')).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')
    return hmac.compare_digest(computed, expected_challenge)


def _normalize_scopes(raw_scopes) -> list[str]:
    if isinstance(raw_scopes, str):
        requested = [s for s in raw_scopes.split() if s]
    elif isinstance(raw_scopes, list):
        requested = [str(s).strip() for s in raw_scopes if str(s).strip()]
    else:
        requested = []
    if not requested:
        return list(DEFAULT_OAUTH_SCOPES)
    return [s for s in requested if s in MCP_SCOPES]


# =============================================================================
# RFC 9728 & RFC 8414 Discovery Endpoints
# =============================================================================

class ProtectedResourceMetadataView(APIView):
    """RFC 9728: OAuth 2.0 Protected Resource Metadata."""
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        base = _public_base_url(request)
        return Response({
            'resource': _canonical_resource(request),
            'authorization_servers': [base],
            'scopes_supported': list(ALL_SCOPES),
            'bearer_methods_supported': ['header'],
            'resource_documentation': f"{base}/api/integration/ai-openapi.json",
        })


class AuthorizationServerMetadataView(APIView):
    """RFC 8414: OAuth 2.0 Authorization Server Metadata."""
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        base = _public_base_url(request)
        return Response({
            'issuer': base,
            'authorization_endpoint': f"{base}/oauth/authorize",
            'token_endpoint': f"{base}/oauth/token",
            'registration_endpoint': f"{base}/oauth/register",
            'revocation_endpoint': f"{base}/oauth/revoke",
            'scopes_supported': list(ALL_SCOPES),
            'response_types_supported': ['code'],
            'grant_types_supported': ['authorization_code', 'refresh_token'],
            'code_challenge_methods_supported': ['S256'],
            'token_endpoint_auth_methods_supported': ['none', 'client_secret_post', 'client_secret_basic'],
            'client_id_metadata_document_supported': True,
        })


# =============================================================================
# RFC 7591 Dynamic Client Registration
# =============================================================================

class DynamicClientRegistrationView(APIView):
    """RFC 7591: Dynamic Client Registration for remote MCP clients."""
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        data = request.data or {}
        client_name = str(data.get('client_name', 'MCP Client')).strip()[:150] or 'MCP Client'
        redirect_uris = data.get('redirect_uris') or []
        if not isinstance(redirect_uris, list) or not redirect_uris:
            return Response(
                {'error': 'invalid_client_metadata', 'error_description': 'redirect_uris must be a non-empty list.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        invalid = [u for u in redirect_uris if not _is_valid_redirect_uri(str(u))]
        if invalid:
            return Response(
                {'error': 'invalid_redirect_uri', 'error_description': f'Invalid redirect_uri(s): {invalid}'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        auth_method = str(data.get('token_endpoint_auth_method', 'none'))
        is_public = auth_method == 'none'
        raw_secret = ''
        secret_hash = ''
        if not is_public:
            raw_secret = f"cv_sec_{secrets.token_urlsafe(32)}"
            secret_hash = hash_secret(raw_secret)

        client = OAuthClient.objects.create(
            client_name=client_name,
            redirect_uris=[str(u) for u in redirect_uris],
            is_public=is_public,
            token_endpoint_auth_method=auth_method,
            client_secret_hash=secret_hash,
        )

        payload = {
            'client_id': client.client_id,
            'client_name': client.client_name,
            'redirect_uris': client.redirect_uris,
            'token_endpoint_auth_method': client.token_endpoint_auth_method,
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'],
        }
        if raw_secret:
            payload['client_secret'] = raw_secret
        return Response(payload, status=status.HTTP_201_CREATED)


# =============================================================================
# OAuth 2.1 Authorization, Token & Revocation
# =============================================================================

class OAuthAuthorizeRedirectView(APIView):
    """
    Same-origin browser entry point for OAuth 2.1 authorization_endpoint.
    Redirects the user's browser straight to the Cenvora React consent screen
    while keeping `authorization_endpoint` same-origin with `issuer`.
    """
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        query = request.META.get('QUERY_STRING', '')
        target = f"{_frontend_base_url()}/oauth/authorize"
        if query:
            target = f"{target}?{query}"
        return HttpResponseRedirect(target)


class OAuthAuthorizeView(APIView):
    """
    OAuth 2.1 Authorization Endpoint (PKCE S256 mandatory, RFC 8707 resource indicator).
    GET returns consent screen metadata for the frontend (or redirect info).
    POST approves consent and returns redirect URL with short-lived authorization code.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        client_id = request.query_params.get('client_id', '')
        redirect_uri = request.query_params.get('redirect_uri', '')
        code_challenge = request.query_params.get('code_challenge', '')
        code_challenge_method = request.query_params.get('code_challenge_method', '')
        resource = request.query_params.get('resource') or _canonical_resource(request)
        state = request.query_params.get('state', '')
        scopes = _normalize_scopes(request.query_params.get('scope', ''))

        if code_challenge_method != 'S256' or not code_challenge:
            return Response(
                {'error': 'invalid_request', 'error_description': 'PKCE with code_challenge_method=S256 is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        client = _resolve_oauth_client(client_id)
        if not client:
            return Response(
                {'error': 'invalid_client', 'error_description': 'Unknown client_id.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not _redirect_uri_matches(redirect_uri, client.redirect_uris or []):
            return Response(
                {'error': 'invalid_redirect_uri', 'error_description': 'redirect_uri does not match registered URIs.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response({
            'client_id': client.client_id,
            'client_name': client.client_name,
            'redirect_uri': redirect_uri,
            'resource': resource,
            'state': state,
            'scopes': [{'scope': s, 'description': MCP_SCOPES[s]} for s in scopes],
            'plan_eligible': user_has_mcp_plan(request.user),
        })

    def post(self, request):
        if not user_has_mcp_plan(request.user):
            return Response(
                {'error': 'access_denied', 'error_description': 'AI Connectors (MCP) require an active Pro or Business plan.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        data = request.data or {}
        if data.get('approved') is False:
            redirect_uri = str(data.get('redirect_uri', ''))
            state = str(data.get('state', ''))
            params = {'error': 'access_denied'}
            if state:
                params['state'] = state
            return Response({'redirect_url': f"{redirect_uri}?{urlencode(params)}"})

        client_id = str(data.get('client_id', ''))
        redirect_uri = str(data.get('redirect_uri', ''))
        code_challenge = str(data.get('code_challenge', ''))
        code_challenge_method = str(data.get('code_challenge_method', ''))
        resource = str(data.get('resource') or _canonical_resource(request)).rstrip('/')
        state = str(data.get('state', ''))
        scopes = _normalize_scopes(data.get('scopes') or data.get('scope', ''))

        if code_challenge_method != 'S256' or not code_challenge:
            return Response(
                {'error': 'invalid_request', 'error_description': 'PKCE S256 is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        expected_resource = _canonical_resource(request).rstrip('/')
        if resource != expected_resource:
            return Response(
                {'error': 'invalid_target', 'error_description': f'Resource must match {expected_resource}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        client = _resolve_oauth_client(client_id)
        if not client or not _redirect_uri_matches(redirect_uri, client.redirect_uris or []):
            return Response(
                {'error': 'invalid_client', 'error_description': 'Invalid client_id or redirect_uri.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not scopes:
            return Response(
                {'error': 'invalid_scope', 'error_description': 'At least one valid scope is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_code = secrets.token_urlsafe(32)
        OAuthAuthorizationCode.objects.create(
            code_hash=hash_secret(raw_code),
            client=client,
            user=request.user,
            redirect_uri=redirect_uri,
            scopes=scopes,
            code_challenge=code_challenge,
            code_challenge_method='S256',
            resource=resource,
            expires_at=default_code_expiry(),
        )

        params = {'code': raw_code}
        if state:
            params['state'] = state
        return Response({
            'code': raw_code,
            'redirect_url': f"{redirect_uri}?{urlencode(params)}",
        }, status=status.HTTP_200_OK)


class OAuthTokenView(APIView):
    """OAuth 2.1 Token Endpoint: authorization_code (PKCE S256) and rotating refresh_token."""
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def _authenticate_client(self, request, client_id: str, client_secret: str) -> OAuthClient | None:
        client = _resolve_oauth_client(client_id)
        if not client:
            return None
        if not client.is_public:
            if not client_secret or not hmac.compare_digest(hash_secret(client_secret), client.client_secret_hash):
                return None
        return client

    def _issue_token_pair(self, client: OAuthClient, user, scopes: list[str], resource: str) -> dict:
        raw_access, prefix, access_hash = generate_token('cv_mcp_')
        access_obj = ScopedAccessToken.objects.create(
            user=user,
            client=client,
            token_type='oauth',
            name=client.client_name,
            token_prefix=prefix,
            token_hash=access_hash,
            scopes=scopes,
            resource=resource,
            expires_at=default_access_token_expiry(),
        )

        raw_refresh = f"cv_ref_{secrets.token_urlsafe(32)}"
        OAuthRefreshToken.objects.create(
            token_hash=hash_secret(raw_refresh),
            client=client,
            user=user,
            access_token=access_obj,
            scopes=scopes,
            resource=resource,
            expires_at=default_refresh_token_expiry(),
        )

        return {
            'access_token': raw_access,
            'token_type': 'Bearer',
            'expires_in': 3600,
            'refresh_token': raw_refresh,
            'scope': ' '.join(scopes),
            'resource': resource,
        }

    def post(self, request):
        data = request.data or {}
        grant_type = str(data.get('grant_type', ''))
        client_id = str(data.get('client_id', ''))
        client_secret = str(data.get('client_secret', ''))

        # Support HTTP Basic client auth
        auth_header = request.headers.get('Authorization', '')
        if auth_header.startswith('Basic '):
            try:
                decoded = base64.b64decode(auth_header[6:].strip()).decode('utf-8')
                basic_id, basic_secret = decoded.split(':', 1)
                client_id = client_id or basic_id
                client_secret = client_secret or basic_secret
            except Exception:
                return Response({'error': 'invalid_client'}, status=status.HTTP_401_UNAUTHORIZED)

        client = self._authenticate_client(request, client_id, client_secret)
        if not client:
            return Response(
                {'error': 'invalid_client', 'error_description': 'Client authentication failed.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if grant_type == 'authorization_code':
            code = str(data.get('code', ''))
            redirect_uri = str(data.get('redirect_uri', ''))
            code_verifier = str(data.get('code_verifier', ''))
            requested_resource = str(data.get('resource', '')).rstrip('/')

            with transaction.atomic():
                auth_code = OAuthAuthorizationCode.objects.select_for_update().filter(
                    code_hash=hash_secret(code),
                    client=client,
                ).first()

                if not auth_code or not auth_code.is_valid:
                    return Response(
                        {'error': 'invalid_grant', 'error_description': 'Authorization code is invalid or expired.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if auth_code.redirect_uri != redirect_uri:
                    return Response(
                        {'error': 'invalid_grant', 'error_description': 'redirect_uri mismatch.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if not _verify_pkce_s256(code_verifier, auth_code.code_challenge):
                    return Response(
                        {'error': 'invalid_grant', 'error_description': 'PKCE code_verifier verification failed.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if requested_resource and requested_resource != auth_code.resource.rstrip('/'):
                    return Response(
                        {'error': 'invalid_target', 'error_description': 'Resource mismatch with authorization request.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                auth_code.used_at = timezone.now()
                auth_code.save(update_fields=['used_at'])

                payload = self._issue_token_pair(client, auth_code.user, auth_code.scopes, auth_code.resource)
                return Response(payload)

        if grant_type == 'refresh_token':
            raw_refresh = str(data.get('refresh_token', ''))
            with transaction.atomic():
                refresh_obj = OAuthRefreshToken.objects.select_for_update().filter(
                    token_hash=hash_secret(raw_refresh),
                    client=client,
                ).first()

                if not refresh_obj or not refresh_obj.is_active:
                    return Response(
                        {'error': 'invalid_grant', 'error_description': 'Refresh token is invalid or expired.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                # Rotate refresh token & revoke old pair
                now = timezone.now()
                refresh_obj.revoked_at = now
                refresh_obj.save(update_fields=['revoked_at'])
                refresh_obj.access_token.revoked_at = now
                refresh_obj.access_token.save(update_fields=['revoked_at'])

                payload = self._issue_token_pair(client, refresh_obj.user, refresh_obj.scopes, refresh_obj.resource)
                return Response(payload)

        return Response(
            {'error': 'unsupported_grant_type', 'error_description': f'Unsupported grant_type: {grant_type}'},
            status=status.HTTP_400_BAD_REQUEST,
        )


class OAuthRevokeView(APIView):
    """RFC 7009: Token Revocation Endpoint."""
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        raw_token = str((request.data or {}).get('token', '')).strip()
        if raw_token:
            token_hash = hash_secret(raw_token)
            now = timezone.now()
            ScopedAccessToken.objects.filter(token_hash=token_hash, revoked_at__isnull=True).update(revoked_at=now)
            OAuthRefreshToken.objects.filter(token_hash=token_hash, revoked_at__isnull=True).update(revoked_at=now)
        return Response({'revoked': True})


# =============================================================================
# Internal Introspection & Audit Endpoints (Used by FastMCP container)
# =============================================================================

class TokenIntrospectView(APIView):
    """Validates an MCP Bearer token and returns user, role, scopes, and plan eligibility."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        token = getattr(request, 'mcp_token', None)
        if token is None:
            return Response(
                {'active': False, 'error': 'Scoped MCP token required.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        plan_ok = user_has_mcp_plan(request.user)
        return Response({
            'active': True,
            'plan_eligible': plan_ok,
            'user_id': str(request.user.id),
            'user_email': getattr(request.user, 'email', ''),
            'role': getattr(request.user, 'role', 'owner'),
            'client_name': getattr(request, 'mcp_client_name', token.name),
            'scopes': list(token.scopes or []),
            'resource': token.resource,
            'token_id': str(token.id),
        })


class MCPToolAuditView(APIView):
    """GET lists recent MCP tool call logs for the user; POST records a tool call from FastMCP."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        limit = min(int(request.query_params.get('limit', 50)), 200)
        logs = MCPToolCallLog.objects.filter(user=request.user)[:limit]
        return Response(MCPToolCallLogSerializer(logs, many=True).data)

    def post(self, request):
        data = request.data or {}
        token = getattr(request, 'mcp_token', None)
        log = MCPToolCallLog.objects.create(
            user=request.user,
            token=token,
            client_name=str(data.get('client_name') or getattr(request, 'mcp_client_name', ''))[:120],
            tool_name=str(data.get('tool_name', 'unknown'))[:120],
            idempotency_key=str(data.get('idempotency_key', ''))[:120],
            status=data.get('status', 'success') if data.get('status') in ('success', 'error', 'denied') else 'success',
            duration_ms=max(0, int(data.get('duration_ms', 0) or 0)),
            error_summary=str(data.get('error_summary', ''))[:1000],
        )
        return Response({'id': str(log.id)}, status=status.HTTP_201_CREATED)


# =============================================================================
# Settings UI: Connected Apps & Scoped API Keys Management
# =============================================================================

class ConnectorTokenListCreateView(APIView):
    """List connected OAuth apps / scoped API keys, or create a new scoped API key."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        tokens = ScopedAccessToken.objects.filter(user=request.user).select_related('client')
        return Response({
            'mcp_endpoint': _canonical_resource(request),
            'openapi_url': f"{_public_base_url(request)}/api/integration/ai-openapi.json",
            'plan_eligible': user_has_mcp_plan(request.user),
            'available_scopes': ScopeCatalogSerializer.all_items(),
            'tokens': ScopedTokenSerializer(tokens, many=True).data,
        })

    def post(self, request):
        if not user_has_mcp_plan(request.user):
            return Response(
                {'error': 'AI Connectors (MCP) require an active Pro or Business plan.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = CreateScopedApiKeySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        raw_token, prefix, token_hash = generate_token('cv_pat_')
        expires_at = None
        if vd.get('expires_in_days'):
            expires_at = timezone.now() + timedelta(days=vd['expires_in_days'])

        token_obj = ScopedAccessToken.objects.create(
            user=request.user,
            token_type='api_key',
            name=vd['name'],
            token_prefix=prefix,
            token_hash=token_hash,
            scopes=vd['scopes'],
            resource=_canonical_resource(request),
            expires_at=expires_at,
        )

        data = ScopedTokenSerializer(token_obj).data
        # Raw token is shown exactly once on creation
        data['token'] = raw_token
        return Response(data, status=status.HTTP_201_CREATED)


class ConnectorTokenRevokeView(APIView):
    """Revoke a connected OAuth app token or scoped API key."""
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, pk):
        token_obj = ScopedAccessToken.objects.filter(id=pk, user=request.user).first()
        if not token_obj:
            return Response({'error': 'Token not found.'}, status=status.HTTP_404_NOT_FOUND)
        if token_obj.revoked_at is None:
            now = timezone.now()
            token_obj.revoked_at = now
            token_obj.save(update_fields=['revoked_at'])
            OAuthRefreshToken.objects.filter(access_token=token_obj, revoked_at__isnull=True).update(revoked_at=now)
        return Response({'revoked': True, 'id': str(token_obj.id)})


# =============================================================================
# Curated OpenAPI 3.1 Subset (ChatGPT Custom GPT Actions Compatibility)
# =============================================================================

class OpenAPIActionsSubsetView(APIView):
    """Clean, curated OpenAPI 3.1 spec for ChatGPT Custom GPT Actions & non-MCP clients."""
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        base = _public_base_url(request)
        spec = {
            'openapi': '3.1.0',
            'info': {
                'title': 'Cenvora AI Actions API',
                'version': '1.0.0',
                'description': 'Curated business operations API for Cenvora ERP (billing, CRM, inventory, ledger, analytics, HR).',
            },
            'servers': [{'url': base}],
            'components': {
                'securitySchemes': {
                    'bearerAuth': {'type': 'http', 'scheme': 'bearer'},
                },
            },
            'security': [{'bearerAuth': []}],
            'paths': {
                '/api/billing/invoices/': {
                    'get': {'operationId': 'cenvora_search_invoices', 'summary': 'Search sales invoices', 'responses': {'200': {'description': 'OK'}}},
                    'post': {'operationId': 'cenvora_create_gst_invoice', 'summary': 'Create GST sales invoice (draft or final)', 'responses': {'201': {'description': 'Created'}}},
                },
                '/api/crm/leads/': {
                    'get': {'operationId': 'cenvora_search_leads', 'summary': 'Search CRM leads', 'responses': {'200': {'description': 'OK'}}},
                    'post': {'operationId': 'cenvora_create_lead', 'summary': 'Create a CRM lead', 'responses': {'201': {'description': 'Created'}}},
                },
                '/api/inventory/products/': {
                    'get': {'operationId': 'cenvora_search_products', 'summary': 'Search inventory products & stock', 'responses': {'200': {'description': 'OK'}}},
                },
                '/api/ledger/trial-balance/': {
                    'get': {'operationId': 'cenvora_get_trial_balance', 'summary': 'Get current Trial Balance', 'responses': {'200': {'description': 'OK'}}},
                },
                '/api/analytics/dashboard/': {
                    'get': {'operationId': 'cenvora_get_business_snapshot', 'summary': 'Get business health KPIs snapshot', 'responses': {'200': {'description': 'OK'}}},
                },
            },
        }
        return JsonResponse(spec)
