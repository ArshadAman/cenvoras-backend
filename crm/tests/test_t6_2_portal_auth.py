from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from subscription.models import Plan, TenantSubscription
from users.models import User


class PortalHandoffAndLogoutTests(TestCase):
    def setUp(self):
        cache.clear()
        self.erp_plan, _ = Plan.objects.get_or_create(
            code='erp_only_test',
            defaults={'name': 'ERP Only', 'monthly_price': 999, 'has_erp': True, 'has_crm': False},
        )
        self.bundle_plan, _ = Plan.objects.get_or_create(
            code='bundle_test',
            defaults={'name': 'Bundle', 'monthly_price': 1999, 'has_erp': True, 'has_crm': True},
        )

        self.erp_user = User.objects.create_user(
            username='erp_only_u', email='erp_only@cenvora.in', password='pw', role='admin'
        )
        TenantSubscription.objects.create(
            tenant=self.erp_user,
            plan=self.erp_plan,
            status='active',
            has_erp=True,
            has_crm=False,
            current_period_end=timezone.now() + timedelta(days=30),
        )

        self.bundle_user = User.objects.create_user(
            username='bundle_u', email='bundle@cenvora.in', password='pw', role='admin'
        )
        TenantSubscription.objects.create(
            tenant=self.bundle_user,
            plan=self.bundle_plan,
            status='active',
            has_erp=True,
            has_crm=True,
            current_period_end=timezone.now() + timedelta(days=30),
        )

    def test_erp_only_user_cannot_create_or_exchange_crm_handoff(self):
        client = APIClient()
        client.force_authenticate(self.erp_user)
        resp = client.post('/api/users/create-handoff/', {'target_surface': 'crm'}, format='json')
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data.get('code'), 'CRM_UPGRADE_REQUIRED')

        # Even if a legacy handoff code existed for this user, exchanging it for CRM must fail
        cache.set('auth:handoff:legacy_code_1', str(self.erp_user.id), timeout=60)
        anon = APIClient()
        ex_resp = anon.post(
            '/api/users/exchange-handoff/',
            {'code': 'legacy_code_1', 'target_surface': 'crm'},
            format='json',
        )
        self.assertEqual(ex_resp.status_code, 403)
        self.assertEqual(ex_resp.data.get('code'), 'CRM_UPGRADE_REQUIRED')

    def test_bundle_user_can_handoff_between_erp_and_crm(self):
        client = APIClient()
        client.force_authenticate(self.bundle_user)
        resp = client.post('/api/users/create-handoff/', {'target_surface': 'crm'}, format='json')
        self.assertEqual(resp.status_code, 200)
        code = resp.data['handoff_code']

        anon = APIClient()
        ex_resp = anon.post('/api/users/exchange-handoff/', {'code': code}, format='json')
        self.assertEqual(ex_resp.status_code, 200)
        self.assertIn('token', ex_resp.data)
        self.assertEqual(ex_resp.data['target_surface'], 'crm')
        self.assertTrue(ex_resp.data['entitlements']['has_crm'])

        # One-time use: second exchange fails
        ex_resp2 = anon.post('/api/users/exchange-handoff/', {'code': code}, format='json')
        self.assertEqual(ex_resp2.status_code, 400)

    def test_logout_revokes_refresh_jti_in_cache(self):
        refresh = RefreshToken.for_user(self.bundle_user)
        jti = refresh.get('jti')
        client = APIClient()
        resp = client.post('/api/users/logout/', {'refresh': str(refresh)}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['success'])
        self.assertEqual(cache.get(f'auth:revoked_jti:{jti}'), 1)
