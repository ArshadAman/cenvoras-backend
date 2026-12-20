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
    hash_meta_email,
    hash_meta_phone,
    verify_webhook_signature,
)
from crm.meta_crypto import decrypt_meta_token, encrypt_meta_token
from crm.models import (
    ActivityLog,
    AgencyInvoice,
    AgencyPayment,
    Contact,
    Deal,
    MetaAdConnection,
    MetaAdInsightDaily,
    MetaAdMediaAsset,
    MetaAutomationRule,
    MetaConversionEvent,
    MetaCustomAudience,
    MetaLeadFormMapping,
    MetaLeadWebhookEvent,
    MetaManagedCampaign,
    Pipeline,
    PipelineStage,
)
from crm.serializers_integrations import MetaAdConnectionSerializer
from crm.tasks_meta import (
    _parse_lead_fields,
    backfill_meta_form_leads_task,
    evaluate_meta_automation_rules_task,
    process_meta_leadgen_event,
    sync_deal_stage_to_meta_task,
    sync_invoice_payment_to_meta_capi_task,
)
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

    def test_pii_hashing_normalization(self):
        self.assertEqual(hash_meta_email('  Arshad@Example.COM '), hash_meta_email('arshad@example.com'))
        self.assertEqual(hash_meta_phone('9876543210'), hash_meta_phone('+91 98765-43210'))

    @patch('crm.tasks_meta.fetch_leadgen_data')
    def test_form_level_routing_override(self, mock_fetch):
        alt_campaign = LeadCampaign.objects.create(
            tenant=self.tenant,
            name='VIP Form Campaign',
            group=self.group,
        )
        MetaLeadFormMapping.objects.create(
            tenant=self.tenant,
            connection=self.conn,
            meta_form_id='frm_vip',
            meta_form_name='VIP Inquiry',
            target_type='lead_campaign',
            target_campaign=alt_campaign,
        )
        mock_fetch.return_value = {
            'id': 'lg_vip_1',
            'form_id': 'frm_vip',
            'campaign_name': 'VIP Ads',
            'field_data': [
                {'name': 'full_name', 'values': ['VIP Buyer']},
                {'name': 'phone_number', 'values': ['+91 9111122222']},
            ],
        }
        evt = MetaLeadWebhookEvent.objects.create(
            page_id='page_111',
            leadgen_id='lg_vip_1',
            form_id='frm_vip',
        )
        res = process_meta_leadgen_event(str(evt.id))
        self.assertEqual(res['status'], 'processed')
        self.assertEqual(Lead.objects.filter(campaign=alt_campaign).count(), 1)
        self.assertEqual(Lead.objects.filter(campaign=self.campaign).count(), 0)
        mapping = MetaLeadFormMapping.objects.get(connection=self.conn, meta_form_id='frm_vip')
        self.assertEqual(mapping.leads_captured, 1)

    @patch('crm.tasks_meta.update_custom_audience_users')
    @patch('crm.tasks_meta.create_custom_audience')
    @patch('crm.tasks_meta.send_capi_events')
    def test_sync_deal_stage_fires_capi_and_moves_audience(self, mock_capi, mock_create_aud, mock_update_aud):
        self.conn.dataset_pixel_id = '999888777'
        self.conn.ad_account_id = 'act_123456'
        self.conn.encrypted_user_token = encrypt_meta_token('user_tok_xyz')
        self.conn.save()

        mock_capi.return_value = {'fbtrace_id': 'trace_abc'}
        mock_create_aud.side_effect = [{'id': 'aud_old'}, {'id': 'aud_new'}]

        pipeline = Pipeline.objects.create(tenant=self.tenant, name='Sales')
        stage_won = PipelineStage.objects.create(
            pipeline=pipeline, name='Closed Won', order=1, is_won=True
        )
        contact = Contact.objects.create(
            tenant=self.tenant,
            first_name='Riya',
            email='riya@example.com',
            phone='9876543210',
        )
        deal = Deal.objects.create(
            tenant=self.tenant,
            pipeline=pipeline,
            stage=stage_won,
            primary_contact=contact,
            title='Big Agency Retainer',
            value=50000,
        )
        res = sync_deal_stage_to_meta_task(str(deal.id), 'Proposal', 'Closed Won')
        self.assertEqual(res['capi_sent'], 1)
        self.assertEqual(res['audiences_updated'], 1)
        self.assertEqual(MetaConversionEvent.objects.filter(deal=deal, status='sent', meta_event_name='Purchase').count(), 1)
        self.assertEqual(MetaCustomAudience.objects.filter(connection=self.conn).count(), 2)
        self.assertEqual(mock_update_aud.call_count, 2)

    @patch('crm.tasks_meta.process_meta_leadgen_event.delay')
    @patch('crm.tasks_meta.fetch_form_leads')
    @patch('crm.tasks_meta.fetch_page_lead_forms')
    def test_backfill_deduplicates_existing_leadgen_id(self, mock_forms, mock_leads, mock_delay):
        MetaLeadWebhookEvent.objects.create(page_id='page_111', leadgen_id='old_1')
        mock_forms.return_value = [{'id': 'frm_a', 'name': 'Form A'}]
        mock_leads.return_value = {
            'data': [{'id': 'old_1'}, {'id': 'new_2'}],
            'paging': {},
        }
        res = backfill_meta_form_leads_task(str(self.conn.id), days=30)
        self.assertEqual(res['enqueued'], 1)
        mock_delay.assert_called_once()

    def test_insights_campaigns_endpoint(self):
        from django.utils import timezone

        self.client.force_authenticate(self.tenant)
        MetaAdInsightDaily.objects.create(
            tenant=self.tenant,
            connection=self.conn,
            date=timezone.now().date(),
            meta_campaign_id='cmp_1',
            meta_campaign_name='Search Scale',
            spend=1000,
            impressions=5000,
            clicks=250,
            leads_count=10,
        )
        with patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            resp = self.client.get('/api/crm/integrations/meta/insights/campaigns/?days=30')
        self.assertEqual(resp.status_code, 200)
        camps = resp.json()['campaigns']
        self.assertEqual(len(camps), 1)
        self.assertEqual(camps[0]['cost_per_lead'], 100.0)
        self.assertEqual(camps[0]['ctr'], 5.0)

    @patch('crm.views_integrations.fetch_ad_account_pixels')
    def test_connection_pixels_endpoint(self, mock_pixels):
        self.conn.ad_account_id = 'act_123456'
        self.conn.encrypted_user_token = encrypt_meta_token('user_tok_xyz')
        self.conn.save()
        mock_pixels.return_value = [{'id': '111222333444', 'name': 'Cenvora CRM Dataset'}]
        self.client.force_authenticate(self.tenant)
        with patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            resp = self.client.get(f'/api/crm/integrations/meta/connections/{self.conn.id}/pixels/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['pixels'], [
            {'id': '111222333444', 'name': 'Cenvora CRM Dataset', 'ad_account_id': 'act_123456'}
        ])

    def test_launch_campaign_enforces_spend_cap_and_rbac(self):
        self.conn.ad_account_id = 'act_123456'
        self.conn.max_daily_budget = 5000
        self.conn.encrypted_user_token = encrypt_meta_token('user_tok_xyz')
        self.conn.save()

        # Non-manager rep denied (403)
        rep = User.objects.create_user(
            email='rep@example.com',
            username='rep_user',
            password='Password123!',
            role='employee',
        )
        self.client.force_authenticate(rep)
        with patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            denied = self.client.post(
                f'/api/crm/integrations/meta/connections/{self.conn.id}/launch-campaign/',
                {'name': 'Rep Test', 'message': 'Hi', 'daily_budget': 500},
                format='json',
            )
        self.assertEqual(denied.status_code, 403)

        # Manager exceeding max_daily_budget rejected (400)
        self.client.force_authenticate(self.tenant)
        with patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            over_cap = self.client.post(
                f'/api/crm/integrations/meta/connections/{self.conn.id}/launch-campaign/',
                {'name': 'Over Cap', 'message': 'Hi', 'daily_budget': 9999},
                format='json',
            )
        self.assertEqual(over_cap.status_code, 400)
        self.assertIn('safety cap', over_cap.json()['detail'])

    @patch('crm.views_integrations.create_ad')
    @patch('crm.views_integrations.create_ad_creative')
    @patch('crm.views_integrations.create_ad_set')
    @patch('crm.views_integrations.create_ad_campaign')
    def test_launch_campaign_idempotent_paused_and_controls(self, mock_cmp, mock_adset, mock_creative, mock_ad):
        self.conn.ad_account_id = 'act_123456'
        self.conn.encrypted_user_token = encrypt_meta_token('user_tok_xyz')
        self.conn.save()

        mock_cmp.return_value = {'id': 'cmp_live_1'}
        mock_adset.return_value = {'id': 'adset_1'}
        mock_creative.return_value = {'id': 'cr_1'}
        mock_ad.return_value = {'id': 'ad_1'}

        self.client.force_authenticate(self.tenant)
        payload = {
            'idempotency_key': 'idem_key_unique_1',
            'name': 'Diwali Lead Blast',
            'goal': 'leads',
            'headline': 'Get 20% Off',
            'message': 'Book your free demo today!',
            'daily_budget': 500,
        }
        with patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            res1 = self.client.post(
                f'/api/crm/integrations/meta/connections/{self.conn.id}/launch-campaign/',
                payload,
                format='json',
            )
            res2 = self.client.post(
                f'/api/crm/integrations/meta/connections/{self.conn.id}/launch-campaign/',
                payload,
                format='json',
            )
        self.assertEqual(res1.status_code, 201)
        self.assertEqual(res1.json()['status'], 'PAUSED')
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(MetaManagedCampaign.objects.filter(tenant=self.tenant).count(), 1)
        mock_cmp.assert_called_once()

        # Test Pause/Resume & budget edit
        with patch('crm.views_integrations.update_campaign_or_adset') as mock_upd, \
             patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            patch_res = self.client.patch(
                '/api/crm/integrations/meta/campaigns/cmp_live_1/',
                {'status': 'ACTIVE', 'daily_budget': 1200},
                format='json',
            )
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(mock_upd.call_count, 4)

    @patch('crm.views_integrations.delete_meta_object')
    @patch('crm.views_integrations.create_ad_set')
    @patch('crm.views_integrations.create_ad_campaign')
    def test_launch_campaign_rollback_on_adset_failure(self, mock_cmp, mock_adset, mock_del):
        from crm.meta_client import MetaAPIError

        self.conn.ad_account_id = 'act_123456'
        self.conn.encrypted_user_token = encrypt_meta_token('user_tok_xyz')
        self.conn.save()

        mock_cmp.return_value = {'id': 'cmp_orphan_1'}
        mock_adset.side_effect = MetaAPIError('Invalid targeting', status_code=400)

        self.client.force_authenticate(self.tenant)
        with patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            res = self.client.post(
                f'/api/crm/integrations/meta/connections/{self.conn.id}/launch-campaign/',
                {'name': 'Fail Test', 'message': 'Hi', 'daily_budget': 500},
                format='json',
            )
        self.assertEqual(res.status_code, 400)
        mock_del.assert_called_once_with('cmp_orphan_1', 'user_tok_xyz')
        self.assertEqual(MetaManagedCampaign.objects.filter(status='FAILED').count(), 1)

    @patch('crm.views_integrations.create_lookalike_audience')
    def test_create_lookalike_audience(self, mock_lal):
        self.conn.ad_account_id = 'act_123456'
        self.conn.encrypted_user_token = encrypt_meta_token('user_tok_xyz')
        self.conn.save()
        aud = MetaCustomAudience.objects.create(
            tenant=self.tenant,
            connection=self.conn,
            stage_key='closed-won',
            audience_name='Cenvora CRM - Closed Won',
            meta_audience_id='aud_src_1',
        )
        mock_lal.return_value = {'id': 'aud_lal_1'}
        self.client.force_authenticate(self.tenant)
        with patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            res = self.client.post(
                f'/api/crm/integrations/meta/audiences/{aud.id}/lookalike/',
                {'ratio': 0.01, 'country': 'IN'},
                format='json',
            )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()['meta_audience_id'], 'aud_lal_1')

    @patch('crm.views_integrations.create_ad')
    @patch('crm.views_integrations.create_ad_creative')
    @patch('crm.views_integrations.create_ad_set')
    @patch('crm.views_integrations.create_ad_campaign')
    def test_launch_studio_cbo_carousel_and_combined_cap(self, mock_cmp, mock_adset, mock_cr, mock_ad):
        self.conn.ad_account_id = 'act_123456'
        self.conn.max_daily_budget = 2000
        self.conn.encrypted_user_token = encrypt_meta_token('user_tok_xyz')
        self.conn.save()

        mock_cmp.return_value = {'id': 'cmp_studio_1'}
        mock_adset.return_value = {'id': 'aset_studio_1'}
        mock_cr.return_value = {'id': 'cr_studio_1'}
        mock_ad.return_value = {'id': 'ad_studio_1'}

        self.client.force_authenticate(self.tenant)
        with patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            res = self.client.post(
                f'/api/crm/integrations/meta/connections/{self.conn.id}/launch-studio/',
                {
                    'idempotency_key': 'studio_key_1',
                    'name': 'Full Studio Launch',
                    'goal': 'leads',
                    'budget_mode': 'CBO',
                    'daily_budget': 1500,
                    'adsets': [
                        {
                            'name': 'Mumbai Founders',
                            'age_min': 24,
                            'age_max': 50,
                            'ads': [
                                {
                                    'name': 'Carousel Ad',
                                    'headline': 'Scale Faster',
                                    'message': 'Try Cenvora CRM free.',
                                    'lead_form_id': 'form_123',
                                    'carousel_cards': [
                                        {'headline': 'Card 1', 'image_hash': 'h1'},
                                        {'headline': 'Card 2', 'image_hash': 'h2'},
                                    ],
                                }
                            ],
                        }
                    ],
                },
                format='json',
            )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()['budget_mode'], 'CBO')
        self.assertEqual(len(res.json()['adsets_tree']), 1)
        mock_cr.assert_called_once()

    def test_media_upload_rejects_invalid_mime(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.conn.ad_account_id = 'act_123456'
        self.conn.save()
        self.client.force_authenticate(self.tenant)
        bad_file = SimpleUploadedFile('evil.exe', b'MZ...', content_type='application/x-msdownload')
        with patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            res = self.client.post(
                f'/api/crm/integrations/meta/connections/{self.conn.id}/media/',
                {'file': bad_file},
            )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(MetaAdMediaAsset.objects.count(), 0)

    @patch('crm.meta_client.update_campaign_or_adset')
    def test_automation_rule_pauses_high_cpl_campaign(self, mock_upd):
        from django.utils import timezone

        self.conn.ad_account_id = 'act_123456'
        self.conn.encrypted_user_token = encrypt_meta_token('user_tok_xyz')
        self.conn.save()
        MetaAdInsightDaily.objects.create(
            tenant=self.tenant,
            connection=self.conn,
            date=timezone.now().date(),
            meta_campaign_id='cmp_bad',
            meta_campaign_name='Expensive Ad',
            spend=2000,
            leads_count=2,  # CPL = 1000 > 500
        )
        rule = MetaAutomationRule.objects.create(
            tenant=self.tenant,
            connection=self.conn,
            name='Pause High CPL',
            metric='cpl',
            operator='gt',
            threshold=500,
            min_spend_guard=500,
            action_type='pause_adset',
        )
        res = evaluate_meta_automation_rules_task()
        self.assertEqual(res['triggered'], 1)
        mock_upd.assert_called_once_with('cmp_bad', 'user_tok_xyz', status='PAUSED')
        rule.refresh_from_db()
        self.assertEqual(rule.trigger_count, 1)

    def test_convert_lead_preserves_meta_attribution_and_cash_roas(self):
        from django.utils import timezone

        pipeline = Pipeline.objects.create(tenant=self.tenant, name='Default Sales', is_default=True)
        PipelineStage.objects.create(pipeline=pipeline, name='Qualification', order=1)
        won_stage = PipelineStage.objects.create(pipeline=pipeline, name='Closed Won', order=2, is_won=True)

        lead = Lead.objects.create(
            tenant=self.tenant,
            campaign=self.campaign,
            name='Neha Kapoor',
            phone='+91 9811122334',
            email='neha@example.com',
            source='meta_ads',
            metadata={
                'source': 'meta_ads',
                'campaign_id': 'cmp_123',
                'campaign_name': 'Diwali Meta Ads',
                'ad_id': 'ad_456',
                'leadgen_id': 'lg_789',
            },
        )
        self.client.force_authenticate(self.tenant)
        with patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            conv = self.client.post(
                f'/api/crm/leads/{lead.id}/convert/',
                {'create_deal': True, 'deal_value': 25000},
                format='json',
            )
        self.assertEqual(conv.status_code, 201)
        deal = Deal.objects.get(id=conv.json()['deal_id'])
        contact = Contact.objects.get(id=conv.json()['contact_id'])
        self.assertEqual(deal.custom_data['meta_ads']['campaign_id'], 'cmp_123')
        self.assertEqual(contact.custom_data['meta_ads']['leadgen_id'], 'lg_789')

        # Record payment and verify Cash ROAS + CAPI Purchase
        deal.stage = won_stage
        deal.save()
        inv = AgencyInvoice.objects.create(
            tenant=self.tenant,
            invoice_number='INV-META-1',
            deal=deal,
            contact=contact,
            total_amount=25000,
            balance_due=25000,
        )
        AgencyPayment.objects.create(
            tenant=self.tenant,
            invoice=inv,
            amount=10000,
            payment_date=timezone.now().date(),
            method='upi',
        )
        MetaAdInsightDaily.objects.create(
            tenant=self.tenant,
            connection=self.conn,
            date=timezone.now().date(),
            meta_campaign_id='cmp_123',
            spend=2000,
            leads_count=5,
        )
        with patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            summary = self.client.get('/api/crm/integrations/meta/insights/?days=30').json()
        self.assertEqual(summary['roas'], 12.5)
        self.assertEqual(summary['collected_revenue'], 10000.0)
        self.assertEqual(summary['cash_roas'], 5.0)

        self.conn.dataset_pixel_id = '999888777'
        self.conn.encrypted_user_token = encrypt_meta_token('user_tok_xyz')
        self.conn.save()
        with patch('crm.tasks_meta.send_capi_events', return_value={'fbtrace_id': 'tr_pay_1'}) as mock_capi:
            res = sync_invoice_payment_to_meta_capi_task(str(inv.id), '10000', 1)
        self.assertEqual(res['sent'], 1)
        mock_capi.assert_called_once()

        with patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True}):
            dash = self.client.get('/api/crm/analytics/overview/?range=30d')
        self.assertEqual(dash.status_code, 200)
        dash_json = dash.json()
        self.assertTrue(dash_json['meta_ads_roi']['has_connection'])
        self.assertEqual(dash_json['meta_ads_roi']['cash_roas'], 5.0)
