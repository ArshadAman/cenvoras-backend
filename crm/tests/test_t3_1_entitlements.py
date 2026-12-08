from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from django.urls import resolve

from subscription.middleware import SubscriptionAccessMiddleware
from subscription.services import get_tenant_entitlements


class EntitlementAndHandoffTests(SimpleTestCase):
    def test_middleware_blocks_erp_only_user_from_crm_api(self):
        mw = SubscriptionAccessMiddleware(lambda req: None)
        fake_user = SimpleNamespace(is_authenticated=True, is_superuser=False, is_lifetime_free=False)
        req = SimpleNamespace(path='/api/crm/deals/', method='GET', user=fake_user)
        with patch('subscription.middleware.is_vip_user', return_value=False), \
             patch('subscription.middleware.get_tenant_entitlements', return_value={'has_erp': True, 'has_crm': False}):
            resp = mw(req)
        self.assertEqual(resp.status_code, 403)
        self.assertIn(b'CRM_UPGRADE_REQUIRED', resp.content)

    def test_middleware_blocks_crm_only_user_from_erp_billing_api(self):
        mw = SubscriptionAccessMiddleware(lambda req: None)
        fake_user = SimpleNamespace(is_authenticated=True, is_superuser=False, is_lifetime_free=False)
        req = SimpleNamespace(path='/api/billing/sales-invoices/', method='GET', user=fake_user)
        with patch('subscription.middleware.is_vip_user', return_value=False), \
             patch('subscription.middleware.get_tenant_entitlements', return_value={'has_erp': False, 'has_crm': True}):
            resp = mw(req)
        self.assertEqual(resp.status_code, 403)
        self.assertIn(b'ERP_UPGRADE_REQUIRED', resp.content)

    def test_superuser_has_both_entitlements(self):
        su = SimpleNamespace(is_authenticated=True, is_superuser=True)
        self.assertEqual(get_tenant_entitlements(su), {'has_erp': True, 'has_crm': True})

    def test_exchange_handoff_route_resolves(self):
        self.assertEqual(resolve('/api/users/exchange-handoff/').url_name, 'exchange_handoff')
