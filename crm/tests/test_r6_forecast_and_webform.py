from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from crm.models import Deal, Pipeline, PipelineStage, WebForm
from subscription.models import Plan, TenantSubscription
from users.models import User


class ForecastAndWebFormDeliveryTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tenant = User.objects.create_user(
            username='r6_tenant', email='r6@cenvora.in', password='pw', role='admin'
        )
        plan, _ = Plan.objects.get_or_create(
            code='r6_bundle',
            defaults={'name': 'R6 Bundle', 'monthly_price': 1999, 'has_crm': True, 'has_erp': True},
        )
        TenantSubscription.objects.create(
            tenant=self.tenant,
            plan=plan,
            status='active',
            has_crm=True,
            has_erp=True,
            current_period_end=timezone.now() + timedelta(days=30),
        )
        self.client = APIClient()
        self.client.force_authenticate(self.tenant)

        self.pipeline = Pipeline.objects.create(tenant=self.tenant, name='Main', is_default=True)
        self.stage_qual = PipelineStage.objects.create(
            pipeline=self.pipeline, name='Qualification', order=0, win_probability=25
        )
        self.stage_won = PipelineStage.objects.create(
            pipeline=self.pipeline, name='Won', order=1, win_probability=100, is_won=True
        )
        Deal.objects.create(
            tenant=self.tenant,
            pipeline=self.pipeline,
            stage=self.stage_qual,
            title='Open Deal 100k',
            value=Decimal('100000.00'),
            status='open',
        )
        Deal.objects.create(
            tenant=self.tenant,
            pipeline=self.pipeline,
            stage=self.stage_won,
            title='Won Deal 50k',
            value=Decimal('50000.00'),
            status='won',
            closed_at=timezone.now() - timedelta(days=10),
        )
        self.webform = WebForm.objects.create(
            tenant=self.tenant,
            name='QA Form',
            slug='qa-delivery-form',
            target_type='deal_pipeline',
            target_pipeline=self.pipeline,
        )

    def test_weighted_pipeline_and_ml_forecast_math(self):
        ov = self.client.get('/api/crm/analytics/overview/?range=30d&refresh=1')
        self.assertEqual(ov.status_code, 200)
        self.assertEqual(ov.data['pipeline']['open_value'], 100000.0)
        self.assertEqual(ov.data['pipeline']['weighted_value'], 25000.0)
        self.assertEqual(ov.data['pipeline']['won_value'], 50000.0)
        self.assertEqual(ov.data['pipeline']['win_rate_pct'], 100.0)

        fc = self.client.get('/api/crm/analytics/forecast/')
        self.assertEqual(fc.status_code, 200)
        self.assertIn('forecasts', fc.data)
        self.assertEqual(len(fc.data['forecasts']), 3)
        self.assertGreater(fc.data['forecasts'][0]['forecast_revenue'], 0)

    def test_webform_test_submit_and_delivery_logs(self):
        ts = self.client.post(f'/api/crm/webforms/{self.webform.id}/test-submit/', {}, format='json')
        self.assertEqual(ts.status_code, 200, ts.data)
        self.assertEqual(ts.data['result']['status'], 'created_crm')

        logs = self.client.get(f'/api/crm/webforms/{self.webform.id}/submissions/')
        self.assertEqual(logs.status_code, 200)
        self.assertGreaterEqual(len(logs.data), 1)
