import base64
import hashlib
import secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from .models import OAuthClient, ScopedAccessToken, hash_secret

User = get_user_model()


def make_pkce():
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')
    return verifier, challenge


class OAuthMCPFlowTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='mcp_tester',
            email='mcp_tester@cenvora.app',
            password='StrongPassword123!',
            is_staff=True,
        )

    def test_discovery_endpoints(self):
        r1 = self.client.get(reverse('oauth-protected-resource'))
        self.assertEqual(r1.status_code, 200)
        self.assertIn('resource', r1.data)
        self.assertIn('authorization_servers', r1.data)

        r2 = self.client.get(reverse('oauth-authorization-server'))
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.data['code_challenge_methods_supported'], ['S256'])
        self.assertTrue(r2.data['client_id_metadata_document_supported'])
        self.assertTrue(r2.data['authorization_endpoint'].endswith('/oauth/authorize'))

        # Browser entry point redirects same-origin -> frontend consent screen
        redir = self.client.get(reverse('oauth-authorize-redirect') + '?state=abc&code_challenge=xyz')
        self.assertEqual(redir.status_code, 302)
        self.assertEqual(redir['Location'], 'https://cenvora.co.in/oauth/authorize?state=abc&code_challenge=xyz')

    def test_dcr_validates_redirect_uris(self):
        bad = self.client.post(reverse('oauth-register'), {
            'client_name': 'Bad Client',
            'redirect_uris': ['http://evil.example.com/cb'],
        }, format='json')
        self.assertEqual(bad.status_code, 400)

        good = self.client.post(reverse('oauth-register'), {
            'client_name': 'Claude Test',
            'redirect_uris': ['https://claude.ai/api/mcp/auth_callback'],
            'token_endpoint_auth_method': 'none',
        }, format='json')
        self.assertEqual(good.status_code, 201)
        self.assertTrue(good.data['client_id'].startswith('cv_client_'))

    def test_full_oauth21_pkce_flow_and_refresh_rotation(self):
        reg = self.client.post(reverse('oauth-register'), {
            'client_name': 'ChatGPT Test',
            'redirect_uris': ['https://chatgpt.com/connector/oauth/callback'],
            'token_endpoint_auth_method': 'none',
        }, format='json')
        client_id = reg.data['client_id']
        verifier, challenge = make_pkce()
        resource = 'http://testserver/mcp'

        self.client.force_authenticate(user=self.user)
        auth_resp = self.client.post(reverse('api-oauth-authorize'), {
            'client_id': client_id,
            'redirect_uri': 'https://chatgpt.com/connector/oauth/callback',
            'code_challenge': challenge,
            'code_challenge_method': 'S256',
            'resource': resource,
            'scopes': ['billing:read', 'crm:write'],
            'state': 'xyz123',
        }, format='json')
        self.assertEqual(auth_resp.status_code, 200)
        code = auth_resp.data['code']

        # Wrong verifier must fail
        self.client.force_authenticate(user=None)
        bad_tok = self.client.post(reverse('oauth-token'), {
            'grant_type': 'authorization_code',
            'client_id': client_id,
            'code': code,
            'redirect_uri': 'https://chatgpt.com/connector/oauth/callback',
            'code_verifier': 'wrong_verifier',
            'resource': resource,
        }, format='json')
        self.assertEqual(bad_tok.status_code, 400)

        # Valid exchange
        tok = self.client.post(reverse('oauth-token'), {
            'grant_type': 'authorization_code',
            'client_id': client_id,
            'code': code,
            'redirect_uri': 'https://chatgpt.com/connector/oauth/callback',
            'code_verifier': verifier,
            'resource': resource,
        }, format='json')
        self.assertEqual(tok.status_code, 200)
        access_token = tok.data['access_token']
        refresh_token = tok.data['refresh_token']
        self.assertTrue(access_token.startswith('cv_mcp_'))

        # Introspect works with Bearer token
        intro = self.client.get(
            reverse('mcp-token-introspect'),
            HTTP_AUTHORIZATION=f'Bearer {access_token}',
        )
        self.assertEqual(intro.status_code, 200)
        self.assertTrue(intro.data['active'])
        self.assertEqual(intro.data['scopes'], ['billing:read', 'crm:write'])

        # Refresh token rotates and revokes old access token
        rotated = self.client.post(reverse('oauth-token'), {
            'grant_type': 'refresh_token',
            'client_id': client_id,
            'refresh_token': refresh_token,
        }, format='json')
        self.assertEqual(rotated.status_code, 200)
        old_intro = self.client.get(
            reverse('mcp-token-introspect'),
            HTTP_AUTHORIZATION=f'Bearer {access_token}',
        )
        self.assertEqual(old_intro.status_code, 401)

    def test_scoped_api_key_lifecycle_and_openapi(self):
        self.client.force_authenticate(user=self.user)
        created = self.client.post(reverse('mcp-token-list-create'), {
            'name': 'CLI Agent Key',
            'scopes': ['billing:read', 'analytics:read'],
            'expires_in_days': 30,
        }, format='json')
        self.assertEqual(created.status_code, 201)
        raw_key = created.data['token']
        token_id = created.data['id']
        self.assertTrue(raw_key.startswith('cv_pat_'))

        # Token is stored hashed, never raw
        db_obj = ScopedAccessToken.objects.get(id=token_id)
        self.assertEqual(db_obj.token_hash, hash_secret(raw_key))

        # Audit log works with scoped key
        self.client.force_authenticate(user=None)
        log_resp = self.client.post(
            reverse('mcp-tool-audit'),
            {'tool_name': 'cenvora_search_invoices', 'status': 'success', 'duration_ms': 42},
            format='json',
            HTTP_AUTHORIZATION=f'Bearer {raw_key}',
        )
        self.assertEqual(log_resp.status_code, 201)

        # Revoke via owner
        self.client.force_authenticate(user=self.user)
        rev = self.client.delete(reverse('mcp-token-revoke', args=[token_id]))
        self.assertEqual(rev.status_code, 200)

        # Revoked key rejected
        self.client.force_authenticate(user=None)
        denied = self.client.get(
            reverse('mcp-token-introspect'),
            HTTP_AUTHORIZATION=f'Bearer {raw_key}',
        )
        self.assertEqual(denied.status_code, 401)

        # OpenAPI subset
        oa = self.client.get(reverse('ai-openapi-subset'))
        self.assertEqual(oa.status_code, 200)
