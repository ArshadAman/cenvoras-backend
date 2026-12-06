from datetime import timedelta
from decimal import Decimal
import json
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http import JsonResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .middleware import SubscriptionAccessMiddleware
from .models import (
    BillingCycle,
    Plan,
    SubscriptionPayment,
    SubscriptionPaymentAction,
    SubscriptionPaymentStatus,
    SubscriptionStatus,
    TenantSubscription,
    WebhookEvent,
)
from .services import MODULE_FEATURES, can_use_feature, get_active_tenant_subscription
from . import tasks


class _UserStub:
    def __init__(self, username='user', *, is_superuser=False, is_lifetime_free=False):
        self.username = username
        self.is_authenticated = True
        self.is_superuser = is_superuser
        self.is_lifetime_free = is_lifetime_free


class TestSubscriptionAccessMiddleware(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.middleware = SubscriptionAccessMiddleware(lambda request: JsonResponse({'ok': True}, status=200))
        self.free_user = _UserStub(username='free-user')
        self.pro_user = _UserStub(username='pro-user')
        self.vip_user = _UserStub(username='vip-user', is_lifetime_free=True)

    def _request(self, path, user):
        request = self.factory.get(path)
        request.user = user
        return self.middleware(request)

    @staticmethod
    def _json(response):
        return json.loads(response.content.decode('utf-8'))

    @patch('subscription.middleware.get_effective_plan_code', return_value='free')
    @patch('subscription.middleware.can_use_feature', return_value=True)
    def test_free_plan_allows_sales_invoice_routes(self, _can_use_feature, _get_plan):
        response = self._request('/api/billing/sales-invoices/', self.free_user)
        self.assertEqual(response.status_code, 200)

    @patch('subscription.middleware.get_effective_plan_code', return_value='free')
    @patch('subscription.middleware.can_use_feature', return_value=True)
    def test_free_plan_allows_payments_routes(self, _can_use_feature, _get_plan):
        response = self._request('/api/billing/payments/', self.free_user)
        self.assertEqual(response.status_code, 200)

    @patch('subscription.middleware.get_effective_plan_code', return_value='free')
    @patch('subscription.middleware.can_use_feature', return_value=True)
    def test_free_plan_blocks_inventory_routes(self, _can_use_feature, _get_plan):
        response = self._request('/api/inventory/products/', self.free_user)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self._json(response).get('code'), 'plan_locked')

    @patch('subscription.middleware.get_effective_plan_code', return_value='free')
    @patch('subscription.middleware.can_use_feature', return_value=True)
    def test_free_plan_blocks_sales_order_routes(self, _can_use_feature, _get_plan):
        response = self._request('/api/billing/sales-orders/', self.free_user)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self._json(response).get('code'), 'plan_locked')

    @patch('subscription.middleware.get_effective_plan_code', return_value='free')
    @patch('subscription.middleware.can_use_feature', return_value=True)
    def test_free_plan_blocks_quotation_routes(self, _can_use_feature, _get_plan):
        response = self._request('/api/billing/quotations/', self.free_user)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self._json(response).get('code'), 'plan_locked')

    @patch('subscription.middleware.get_effective_plan_code', return_value='pro')
    @patch('subscription.middleware.can_use_feature', side_effect=lambda _user, feature: feature != 'multi_warehouse')
    def test_pro_plan_allows_inventory_but_blocks_warehouse(self, _can_use_feature, _get_plan):
        inventory_response = self._request('/api/inventory/products/', self.pro_user)
        warehouse_response = self._request('/api/inventory/warehouses/', self.pro_user)

        self.assertEqual(inventory_response.status_code, 200)
        self.assertEqual(warehouse_response.status_code, 403)
        self.assertEqual(self._json(warehouse_response).get('code'), 'feature_locked')

    @patch('subscription.middleware.get_effective_plan_code', return_value='pro')
    @patch('subscription.middleware.can_use_feature', side_effect=lambda _user, feature: feature != 'sales_forecast')
    def test_pro_plan_blocks_ml_predictions_business_feature(self, _can_use_feature, _get_plan):
        response = self._request('/api/analytics/ml-predictions/', self.pro_user)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self._json(response).get('code'), 'feature_locked')

    @patch('subscription.middleware.get_effective_plan_code', return_value='free')
    @patch('subscription.middleware.can_use_feature', return_value=False)
    def test_vip_user_bypasses_plan_lock(self, _can_use_feature, _get_plan):
        response = self._request('/api/inventory/products/', self.vip_user)
        self.assertEqual(response.status_code, 200)

    @patch('subscription.middleware.get_effective_plan_code', return_value='free')
    @patch('subscription.middleware.can_use_feature', return_value=False)
    def test_vip_user_bypasses_feature_lock(self, _can_use_feature, _get_plan):
        response = self._request('/api/analytics/ml-predictions/', self.vip_user)
        self.assertEqual(response.status_code, 200)


class TestSubscriptionWebhookFollowup(SimpleTestCase):
    @patch('subscription.tasks._handle_payment_failed', return_value={'status': 'failed'})
    @patch('subscription.tasks._handle_payment_success', return_value={'status': 'success'})
    @patch('subscription.tasks._fetch_payment_attempts')
    @patch('subscription.tasks.SubscriptionPayment.objects.select_related')
    def test_pending_followup_marks_failed_on_terminal_failure(
        self,
        mock_select_related,
        mock_fetch_attempts,
        _mock_success,
        mock_failed,
    ):
        payment = type('PaymentStub', (), {'status': 'pending'})()
        mock_select_related.return_value.get.return_value = payment
        mock_fetch_attempts.return_value = [
            {'payment_status': 'PENDING'},
            {'payment_status': 'FAILED'},
        ]

        result = tasks.verify_pending_payment_from_webhook.run(order_id='order-123')

        self.assertEqual(result['status'], 'failed')
        self.assertTrue(mock_failed.called)


User = get_user_model()


@override_settings(
    CASHFREE_CLIENT_ID='test-client-id',
    CASHFREE_CLIENT_SECRET='test-client-secret',
    CASHFREE_ENV='sandbox',
    CASHFREE_ALLOW_UNSIGNED_WEBHOOKS=True,
    CASHFREE_REQUIRE_WEBHOOK_SIGNATURE=False,
)
class TestSubscriptionRelaunchFlows(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.tenant = User.objects.create_user(
            username='sub_relaunch_tenant',
            email='relaunch@cenvora.app',
            password='password123',
            business_name='Relaunch Traders',
            phone='9876543210',
        )
        self.client.force_authenticate(user=self.tenant)
        self.pro_plan = Plan.objects.get(code='pro')

    def test_migration_0016_seeded_pro_pricing_and_features(self):
        self.assertEqual(self.pro_plan.monthly_price, Decimal('2500.00'))
        self.assertEqual(self.pro_plan.original_monthly_price, Decimal('2500.00'))
        self.assertEqual(self.pro_plan.half_yearly_price, Decimal('15000.00'))
        self.assertEqual(self.pro_plan.yearly_price, Decimal('23988.00'))
        self.assertEqual(self.pro_plan.get_price_for_cycle(BillingCycle.HALF_YEARLY), Decimal('15000.00'))
        self.assertEqual(self.pro_plan.get_price_for_cycle(BillingCycle.YEARLY), Decimal('23988.00'))

        fallback_plan = Plan(code='tmp', name='Tmp', monthly_price=Decimal('2500.00'))
        self.assertEqual(fallback_plan.get_price_for_cycle(BillingCycle.HALF_YEARLY), Decimal('15000.00'))

        attached_codes = set(self.pro_plan.features.values_list('code', flat=True))
        for feature_code in MODULE_FEATURES.values():
            self.assertIn(feature_code, attached_codes)

        business_plan = Plan.objects.filter(code='business').first()
        if business_plan:
            self.assertFalse(business_plan.is_active)

    def test_pro_and_vip_entitlements_have_full_module_access(self):
        now = timezone.now()
        TenantSubscription.objects.create(
            tenant=self.tenant,
            plan=self.pro_plan,
            billing_cycle=BillingCycle.HALF_YEARLY,
            status=SubscriptionStatus.ACTIVE,
            current_period_start=now,
            current_period_end=now + timedelta(days=180),
        )
        for feature_code in MODULE_FEATURES.values():
            self.assertTrue(can_use_feature(self.tenant, feature_code))

        vip_user = User.objects.create_user(
            username='vip_relaunch',
            email='vip_relaunch@cenvora.app',
            password='password123',
            is_lifetime_free=True,
        )
        for feature_code in MODULE_FEATURES.values():
            self.assertTrue(can_use_feature(vip_user, feature_code))

    def test_plan_catalog_includes_half_yearly_and_yearly(self):
        response = self.client.get('/api/subscription/plans/')
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['success'])

        pro_entry = next(item for item in payload['data'] if item['code'] == 'pro')
        self.assertEqual(pro_entry['monthly_price'], '2500.00')
        self.assertEqual(pro_entry['half_yearly_price'], '15000.00')
        self.assertEqual(pro_entry['yearly_price'], '23988.00')
        self.assertEqual(pro_entry['cycle_days'][BillingCycle.HALF_YEARLY], 180)
        self.assertEqual(pro_entry['cycle_days'][BillingCycle.YEARLY], 365)

    def test_plan_change_quote_exact_amounts_and_half_yearly_to_yearly_proration(self):
        resp_half = self.client.post(
            '/api/subscription/plan-change/quote/',
            {'target_plan_code': 'pro', 'target_billing_cycle': BillingCycle.HALF_YEARLY},
            format='json',
        )
        self.assertEqual(resp_half.status_code, 200)
        self.assertEqual(resp_half.json()['data']['amount'], '15000.00')
        self.assertEqual(resp_half.json()['data']['action'], SubscriptionPaymentAction.ACTIVATE)

        resp_year = self.client.post(
            '/api/subscription/plan-change/quote/',
            {'target_plan_code': 'pro', 'target_billing_cycle': BillingCycle.YEARLY},
            format='json',
        )
        self.assertEqual(resp_year.status_code, 200)
        self.assertEqual(resp_year.json()['data']['amount'], '23988.00')

        # Active Growth (half_yearly) user halfway through 180-day cycle upgrading to Pro Annual (yearly)
        now = timezone.now()
        TenantSubscription.objects.create(
            tenant=self.tenant,
            plan=self.pro_plan,
            billing_cycle=BillingCycle.HALF_YEARLY,
            status=SubscriptionStatus.ACTIVE,
            current_period_start=now - timedelta(days=90),
            current_period_end=now + timedelta(days=90),
        )
        resp_upgrade = self.client.post(
            '/api/subscription/plan-change/quote/',
            {'target_plan_code': 'pro', 'target_billing_cycle': BillingCycle.YEARLY},
            format='json',
        )
        self.assertEqual(resp_upgrade.status_code, 200)
        data = resp_upgrade.json()['data']
        self.assertEqual(data['action'], SubscriptionPaymentAction.UPGRADE_NOW)
        self.assertEqual(data['new_plan_full_price'], '23988.00')
        credit = Decimal(data['credit'])
        self.assertGreater(credit, Decimal('7400.00'))
        self.assertLess(credit, Decimal('7600.00'))
        self.assertEqual(Decimal(data['amount']), Decimal('23988.00') - credit)

    @patch('subscription.views.send_payment_status_email.delay')
    @patch('subscription.views.requests.get')
    @patch('subscription.views.requests.post')
    def test_create_order_and_confirm_half_yearly_and_yearly(self, mock_post, mock_get, _mock_email):
        for cycle, expected_amount, expected_days in [
            (BillingCycle.HALF_YEARLY, '15000.00', 180),
            (BillingCycle.YEARLY, '23988.00', 365),
        ]:
            TenantSubscription.objects.filter(tenant=self.tenant).delete()

            post_resp = MagicMock(status_code=200)
            post_resp.json.return_value = {
                'cf_order_id': f'cf_{cycle}',
                'payment_session_id': f'sess_{cycle}',
            }
            mock_post.return_value = post_resp

            create_resp = self.client.post(
                '/api/subscription/payments/create-order/',
                {'plan_code': 'pro', 'billing_cycle': cycle, 'force_new_order': True},
                format='json',
            )
            self.assertEqual(create_resp.status_code, 200)
            order_data = create_resp.json()['data']
            self.assertEqual(order_data['amount'], expected_amount)
            self.assertEqual(order_data['billing_cycle'], cycle)

            posted_body = mock_post.call_args.kwargs['json']
            self.assertEqual(Decimal(str(posted_body['order_amount'])), Decimal(expected_amount))

            get_resp = MagicMock(status_code=200)
            get_resp.json.return_value = [{'payment_status': 'SUCCESS', 'cf_payment_id': f'pay_{cycle}'}]
            mock_get.return_value = get_resp

            confirm_resp = self.client.post(
                '/api/subscription/payments/confirm/',
                {'order_id': order_data['order_id']},
                format='json',
            )
            self.assertEqual(confirm_resp.status_code, 200)
            self.assertTrue(confirm_resp.json()['success'])

            sub = TenantSubscription.objects.get(tenant=self.tenant)
            self.assertEqual(sub.billing_cycle, cycle)
            self.assertEqual(sub.status, SubscriptionStatus.ACTIVE)
            delta_days = (sub.current_period_end - sub.current_period_start).days
            self.assertEqual(delta_days, expected_days)

    @patch('subscription.tasks._queue_status_email_once')
    @patch('subscription.tasks._fetch_success_payment_attempt', return_value={'payment_status': 'SUCCESS', 'cf_payment_id': 'cf_pay_wh'})
    @patch('subscription.views.process_cashfree_webhook.delay')
    def test_cashfree_webhook_idempotency_and_activation_duration(self, mock_delay, _mock_verify, _mock_email):
        payment = SubscriptionPayment.objects.create(
            tenant=self.tenant,
            plan=self.pro_plan,
            order_id='order_wh_half_yearly',
            amount=Decimal('15000.00'),
            currency='INR',
            status=SubscriptionPaymentStatus.PENDING,
            action=SubscriptionPaymentAction.ACTIVATE,
            billing_cycle=BillingCycle.HALF_YEARLY,
        )

        webhook_payload = {
            'event': 'PAYMENT_SUCCESS',
            'eventId': 'evt_half_yearly_1',
            'data': {'orderId': payment.order_id, 'paymentId': 'cf_pay_wh'},
        }
        resp1 = self.client.post('/api/subscription/webhooks/cashfree/', webhook_payload, format='json')
        self.assertEqual(resp1.status_code, 200)
        self.assertTrue(mock_delay.called)

        # Simulate Celery task execution
        result = tasks._handle_payment_success(None, payment.order_id, webhook_payload)
        self.assertEqual(result['status'], 'success')

        sub = TenantSubscription.objects.get(tenant=self.tenant)
        self.assertEqual(sub.billing_cycle, BillingCycle.HALF_YEARLY)
        self.assertEqual((sub.current_period_end - sub.current_period_start).days, 180)

        # Idempotent duplicate webhook
        WebhookEvent.objects.create(
            event_id='evt_half_yearly_1',
            event_type='PAYMENT_SUCCESS',
            order_id=payment.order_id,
            processed=True,
        )
        mock_delay.reset_mock()
        resp2 = self.client.post('/api/subscription/webhooks/cashfree/', webhook_payload, format='json')
        self.assertEqual(resp2.status_code, 200)
        self.assertFalse(mock_delay.called)

    def test_get_active_tenant_subscription_uses_cycle_days_for_pending_plan(self):
        now = timezone.now()
        sub = TenantSubscription.objects.create(
            tenant=self.tenant,
            plan=self.pro_plan,
            billing_cycle=BillingCycle.HALF_YEARLY,
            status=SubscriptionStatus.ACTIVE,
            current_period_start=now - timedelta(days=180),
            current_period_end=now + timedelta(days=10),
            pending_plan=Plan.objects.get(code='free'),
            pending_plan_starts_at=now - timedelta(minutes=1),
        )
        active = get_active_tenant_subscription(self.tenant)
        self.assertIsNotNone(active)
        sub.refresh_from_db()
        self.assertEqual((sub.current_period_end - sub.current_period_start).days, 180)
