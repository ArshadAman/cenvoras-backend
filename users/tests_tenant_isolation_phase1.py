from unittest.mock import patch

from django.core.cache import cache
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from users.models import User
from users.views import _forgot_otp_key, _otp_hash


class TenantIsolationPhase1UsersTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.tenant_a = User.objects.create_user(
            username='owner_a@example.com',
            email='owner_a@example.com',
            password='Password123!',
            business_name='Alpha Corp',
            role='admin',
            subscription_tier='PRO',
            is_lifetime_free=True,
        )
        self.tenant_b = User.objects.create_user(
            username='owner_b@example.com',
            email='owner_b@example.com',
            password='Password123!',
            business_name='Beta Corp',
            role='admin',
            subscription_tier='PRO',
            is_lifetime_free=True,
        )
        self.team_url = reverse('team-list')
        self.login_url = reverse('login')

    def test_multi_tenant_same_email_team_provisioning_and_smart_login(self):
        shared_email = 'shared.staff@company.com'

        # Tenant A adds shared_email as manager with PasswordA1!
        self.client.force_authenticate(user=self.tenant_a)
        res_a = self.client.post(self.team_url, {
            'email': shared_email,
            'first_name': 'Sam',
            'last_name': 'Alpha',
            'role': 'manager',
            'password': 'PasswordA1!',
        }, format='json')
        self.assertEqual(res_a.status_code, status.HTTP_201_CREATED, res_a.data)

        # Tenant B adds the exact same email with the exact same password
        self.client.force_authenticate(user=self.tenant_b)
        res_b = self.client.post(self.team_url, {
            'email': shared_email,
            'first_name': 'Sam',
            'last_name': 'Beta',
            'role': 'salesman',
            'password': 'PasswordA1!',
        }, format='json')
        self.assertEqual(res_b.status_code, status.HTTP_201_CREATED, res_b.data)

        user_a = User.objects.get(id=res_a.data['id'])
        user_b = User.objects.get(id=res_b.data['id'])
        self.assertEqual(user_a.username, f"{self.tenant_a.id}:{shared_email}")
        self.assertEqual(user_b.username, f"{self.tenant_b.id}:{shared_email}")

        # Duplicate within SAME tenant is still blocked
        res_dup = self.client.post(self.team_url, {
            'email': shared_email,
            'role': 'employee',
            'password': 'PasswordB1!',
        }, format='json')
        self.assertEqual(res_dup.status_code, status.HTTP_400_BAD_REQUEST)

        # Login with same email + same password -> requires_workspace_selection
        self.client.force_authenticate(user=None)
        res_pick = self.client.post(self.login_url, {
            'username': shared_email,
            'password': 'PasswordA1!',
        }, format='json')
        self.assertEqual(res_pick.status_code, status.HTTP_200_OK)
        self.assertTrue(res_pick.data.get('requires_workspace_selection'))
        self.assertEqual(len(res_pick.data['workspaces']), 2)

        # Login with tenant_id disambiguates directly to JWT
        res_jwt = self.client.post(self.login_url, {
            'username': shared_email,
            'password': 'PasswordA1!',
            'tenant_id': str(self.tenant_b.id),
        }, format='json')
        self.assertEqual(res_jwt.status_code, status.HTTP_200_OK)
        self.assertIn('access', res_jwt.data)
        self.assertIn('refresh', res_jwt.data)

        # If Tenant B's user has a different password, login disambiguates without picker
        user_b.set_password('DifferentPass9!')
        user_b.save()
        res_auto = self.client.post(self.login_url, {
            'username': shared_email,
            'password': 'DifferentPass9!',
        }, format='json')
        self.assertEqual(res_auto.status_code, status.HTTP_200_OK)
        self.assertIn('access', res_auto.data)

    @patch('users.views._send_otp_email')
    def test_safe_password_reset_with_duplicate_emails_and_validators(self, mock_send_otp):
        shared_email = 'multi@company.com'
        u1 = User.objects.create_user(
            username=f"{self.tenant_a.id}:{shared_email}",
            email=shared_email,
            password='OldPassword1!',
            role='employee',
            parent=self.tenant_a,
        )
        u2 = User.objects.create_user(
            username=f"{self.tenant_b.id}:{shared_email}",
            email=shared_email,
            password='OldPassword1!',
            role='employee',
            parent=self.tenant_b,
        )

        res_req = self.client.post(reverse('password_reset_request'), {'email': shared_email}, format='json')
        self.assertEqual(res_req.status_code, status.HTTP_200_OK)

        # Seed known OTP for deterministic confirm test
        otp = '123456'
        cache.set(_forgot_otp_key(shared_email), {'hash': _otp_hash(shared_email, 'forgot', otp), 'attempts': 0}, 300)

        # Weak password rejected by AUTH_PASSWORD_VALIDATORS
        res_weak = self.client.post(reverse('password_reset_otp_confirm'), {
            'email': shared_email,
            'otp': otp,
            'password': '123',
        }, format='json')
        self.assertEqual(res_weak.status_code, status.HTTP_400_BAD_REQUEST)

        # Strong password with tenant_id updates only that tenant's user
        res_ok = self.client.post(reverse('password_reset_otp_confirm'), {
            'email': shared_email,
            'otp': otp,
            'password': 'StrongNewPass99!',
            'tenant_id': str(self.tenant_a.id),
        }, format='json')
        self.assertEqual(res_ok.status_code, status.HTTP_200_OK)
        u1.refresh_from_db()
        u2.refresh_from_db()
        self.assertTrue(u1.check_password('StrongNewPass99!'))
        self.assertFalse(u2.check_password('StrongNewPass99!'))

    def test_team_viewset_privilege_escalation_blocks(self):
        sub_mgr = User.objects.create_user(
            username=f"{self.tenant_a.id}:mgr@alpha.com",
            email='mgr@alpha.com',
            password='Password123!',
            role='manager',
            parent=self.tenant_a,
        )
        # Sub-user cannot access TeamViewSet
        self.client.force_authenticate(user=sub_mgr)
        res_sub = self.client.get(self.team_url)
        self.assertEqual(res_sub.status_code, status.HTTP_403_FORBIDDEN)

        # Root admin cannot create sub-user with role='admin'
        self.client.force_authenticate(user=self.tenant_a)
        res_admin_create = self.client.post(self.team_url, {
            'email': 'rogue@alpha.com',
            'role': 'admin',
            'password': 'Password123!',
        }, format='json')
        self.assertEqual(res_admin_create.status_code, status.HTTP_400_BAD_REQUEST)

        # Root admin cannot promote existing employee to admin
        emp_user = User.objects.create_user(
            username=f"{self.tenant_a.id}:emp@alpha.com",
            email='emp@alpha.com',
            password='Password123!',
            role='employee',
            parent=self.tenant_a,
        )
        res_promote = self.client.patch(
            reverse('team-detail', args=[emp_user.id]),
            {'role': 'admin'},
            format='json',
        )
        self.assertEqual(res_promote.status_code, status.HTTP_400_BAD_REQUEST)
