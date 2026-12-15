import hashlib
import hmac
import json
import os
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from crm.meta_client import (
    CB_FAILURE_THRESHOLD,
    CB_FAIL_KEY,
    CB_OPEN_KEY,
    MetaCircuitOpenError,
    _check_circuit_breaker,
    _record_failure,
    _record_success,
    verify_webhook_signature,
)
from crm.meta_crypto import decrypt_meta_token, encrypt_meta_token
from crm.models import ActivityLog, MetaAdConnection, MetaLeadWebhookEvent
from crm.serializers_integrations import MetaAdConnectionSerializer
from crm.tasks_meta import _parse_lead_fields, process_meta_leadgen_event
from hr.models import Department
from lead_ops.models import EmployeeGroup, Lead, LeadCampaign

User = get_user_model()


class MetaCryptoAndSignatureTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_encrypt_decrypt_roundtrip_and_invalid(self):
        token = 'EAABsbCS1iHgBO1234567890_secret'
        cipher = encrypt_meta_token(token)
        self.assertNotEqual(cipher, token)
        self.assertEqual(decrypt_meta_token(cipher), token)
        with self.assertRaises(ValueError):
            decrypt_meta_token('not-valid-fernet-ciphertext')

    def test_verify_webhook_signature(self):
        body = b'{"object":"page","entry":[]}'
        secret = 'test_app_secret_123'
        good_sig = 'sha256=' + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        self.assertTrue(verify_webhook_signature(body, good_sig, app_secret=secret))
        self.assertFalse(verify_webhook_signature(body, 'sha256=deadbeef', app_secret=secret))
        self.assertFalse(verify_webhook_signature(body, '', app_secret=secret))

    def test_circuit_breaker_opens_and_recovers(self):
        for _ in range(CB_FAILURE_THRESHOLD):
            _record_failure()
        with self.assertRaises(MetaCircuitOpenError):
            _check_circuit_breaker()
        cache.delete(CB_OPEN_KEY)
        _record_success()
        self.assertIsNone(cache.get(CB_FAIL_KEY))

    def test_parse_lead_fields(self):
        parsed = _parse_lead_fields([
            {'name': 'full_name', 'values': ['Arshad Aman']},
            {'name': 'phone_number', 'values': ['+91 9876543210']},
            {'name': 'email', 'values': ['Arshad@Example.com']},
            {'name': 'company_name', 'values': ['Cenvora']},
        ])
        self.assertEqual(parsed['name'], 'Arshad Aman')
        self.assertEqual(parsed['email'], 'arshad@example.com')
        self.assertEqual(parsed['company'], 'Cenvora')


@override_settings(
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
    CELERY_TASK_ALWAYS_EAGER=True,
)
class MetaWebhookAndOAuthTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.env_patch = patch.dict(
            os.environ,
            {
                'META_APP_ID': '1234567890',
                'META_APP_SECRET': 'supersecret',
                'META_WEBHOOK_VERIFY_TOKEN': 'verify_tok_xyz',
                'CRM_FRONTEND_BASE_URL': 'https://crm.cenvora.co.in',
            },
        )
        self.env_patch.start()
        self.tenant = User.objects.create_user(
            email='meta-owner@example.com',
            username='meta_owner',
            password='Password123!',
            role='admin',
            business_name='Meta Test Co',
        )
        self.dept = Department.objects.create(
            tenant=self.tenant,
            name='Sales',
        )
        self.group = EmployeeGroup.objects.create(
            tenant=self.tenant,
            name='Meta Inbound Group',
            department=self.dept,
            manager=self.tenant,
        )
        self.campaign = LeadCampaign.objects.create(
            tenant=self.tenant,
            name='Meta Inbound Campaign',
            group=self.group,
        )
        self.conn = MetaAdConnection.objects.create(
            tenant=self.tenant,
            page_id='page_111',
            page_name='Cenvora Test Page',
            encrypted_page_token=encrypt_meta_token('page_tok_abc'),
            target_type='lead_campaign',
            target_campaign=self.campaign,
            status='active',
        )

    def tearDown(self):
        self.env_patch.stop()

    def test_serializer_never_exposes_tokens(self):
        data = MetaAdConnectionSerializer(self.conn).data
        self.assertNotIn('encrypted_page_token', data)
        self.assertNotIn('encrypted_user_token', data)
        self.assertEqual(data['page_id'], 'page_111')

    def test_webhook_challenge_verification(self):
        ok = self.client.get(
            '/api/crm/integrations/meta/webhook/',
            {'hub.mode': 'subscribe', 'hub.verify_token': 'verify_tok_xyz', 'hub.challenge': 'CHAL123'},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.content.decode(), 'CHAL123')

        bad = self.client.get(
            '/api/crm/integrations/meta/webhook/',
            {'hub.mode': 'subscribe', 'hub.verify_token': 'wrong', 'hub.challenge': 'CHAL123'},
        )
        self.assertEqual(bad.status_code, 403)

    @patch('crm.views_integrations.process_meta_leadgen_event.delay')
    def test_webhook_post_hmac_and_idempotency(self, mock_delay):
        payload = json.dumps({
            'object': 'page',
            'entry': [{
                'id': 'page_111',
                'changes': [{
                    'field': 'leadgen',
                    'value': {'leadgen_id': 'lg_999', 'form_id': 'frm_1', 'ad_id': 'ad_1'},
                }],
            }],
        }).encode('utf-8')

        # Invalid signature rejected
        bad = self.client.post(
            '/api/crm/integrations/meta/webhook/',
            data=payload,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256='sha256=invalid',
        )
        self.assertEqual(bad.status_code, 403)
        mock_delay.assert_not_called()

        sig = 'sha256=' + hmac.new(b'supersecret', payload, hashlib.sha256).hexdigest()
        first = self.client.post(
            '/api/crm/integrations/meta/webhook/',
            data=payload,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=sig,
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()['enqueued'], 1)

        # Duplicate delivery does not create a second event or re-enqueue
        second = self.client.post(
            '/api/crm/integrations/meta/webhook/',
            data=payload,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=sig,
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()['enqueued'], 0)
        self.assertEqual(MetaLeadWebhookEvent.objects.filter(page_id='page_111', leadgen_id='lg_999').count(), 1)
        mock_delay.assert_called_once()

    def test_oauth_callback_rejects_invalid_state(self):
        resp = self.client.get('/api/crm/integrations/meta/callback/?state=forged&code=abc')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('meta_error=invalid_state', resp['Location'])

    @patch('crm.tasks_meta.fetch_leadgen_data')
    def test_process_leadgen_creates_then_deduplicates_activity(self, mock_fetch):
        mock_fetch.return_value = {
            'id': 'lg_1',
            'campaign_name': 'Diwali Meta Ads',
            'field_data': [
                {'name': 'full_name', 'values': ['Priya Sharma']},
                {'name': 'phone_number', 'values': ['+91 9876543210']},
                {'name': 'email', 'values': ['priya@example.com']},
            ],
        }
        evt1 = MetaLeadWebhookEvent.objects.create(page_id='page_111', leadgen_id='lg_1')
        res1 = process_meta_leadgen_event(str(evt1.id))
        self.assertEqual(res1['status'], 'processed')
        self.assertEqual(Lead.objects.filter(campaign=self.campaign).count(), 1)

        # Second lead with same phone attaches ActivityLog instead of duplicating Lead
        evt2 = MetaLeadWebhookEvent.objects.create(page_id='page_111', leadgen_id='lg_2')
        res2 = process_meta_leadgen_event(str(evt2.id))
        self.assertEqual(res2['status'], 'processed')
        self.assertEqual(Lead.objects.filter(campaign=self.campaign).count(), 1)
        self.assertEqual(ActivityLog.objects.filter(tenant=self.tenant).count(), 2)
