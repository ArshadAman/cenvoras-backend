from django.test import SimpleTestCase
from django.urls import resolve

from crm.serializers_forms import PublicWebFormSubmitSerializer
from crm.tasks import compute_lead_idempotency_key


class WebFormAndWebhookTests(SimpleTestCase):
    def test_idempotency_key_is_deterministic_within_5m_bucket(self):
        k1 = compute_lead_idempotency_key('form-1', '9876543210', 'User@Example.com', now_ts=1700000100)
        k2 = compute_lead_idempotency_key('form-1', '9876543210', 'user@example.com', now_ts=1700000150)
        k3 = compute_lead_idempotency_key('form-1', '9876543210', 'user@example.com', now_ts=1700000500)
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)

    def test_public_submit_serializer_defaults(self):
        ser = PublicWebFormSubmitSerializer(data={'data': {'name': 'Aman'}, '_hp': ''})
        self.assertTrue(ser.is_valid(), ser.errors)

    def test_webform_and_webhook_routes_resolve(self):
        self.assertEqual(resolve('/api/crm/webforms/').url_name, 'crm-webforms-list')
        self.assertEqual(resolve('/api/crm/public/forms/contact-us/').url_name, 'crm-public-form-schema')
        self.assertEqual(resolve('/api/crm/public/forms/contact-us/submit/').url_name, 'crm-public-form-submit')
        self.assertEqual(resolve('/api/crm/webhooks/leads/tok_abc123/').url_name, 'crm-webhook-lead-ingest')
