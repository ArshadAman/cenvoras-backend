import datetime
from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from billing.models import Vendor
from billing.models_gst_shield import VendorLegalNotice
from hr.models import Department, Designation, Employee, EmployeeQuery, EmployeeTask, LeaveBalance, LeaveType
from inventory.models import Product
from inventory.models_sidecar import ProductMeta
from users.models import SubscriptionStatus, User


class TenantIsolationPhase4Tests(APITestCase):
    def setUp(self):
        self.tenant_a = User.objects.create_user(
            username='p4_a@example.com', email='p4_a@example.com', password='Password123!',
            business_name='Alpha P4', role='admin', is_lifetime_free=True,
        )
        self.tenant_b = User.objects.create_user(
            username='p4_b@example.com', email='p4_b@example.com', password='Password123!',
            business_name='Beta P4', role='admin', is_lifetime_free=True,
        )
        self.manager_a = User.objects.create_user(
            username=f"{self.tenant_a.id}:mgr@alpha.com", email='mgr@alpha.com',
            password='Password123!', role='manager', parent=self.tenant_a,
            permissions={'sales': 'none', 'purchases': 'none', 'inventory': 'none', 'financials': 'none'},
        )
        self.emp_user_a = User.objects.create_user(
            username=f"{self.tenant_a.id}:emp@alpha.com", email='emp@alpha.com',
            password='Password123!', role='employee', parent=self.tenant_a,
        )

    def test_tenant_scoped_barcodes_and_vendor_notices(self):
        prod_a = Product.objects.create(created_by=self.tenant_a, name='Prod A', price=10, sale_price=12)
        prod_b = Product.objects.create(created_by=self.tenant_b, name='Prod B', price=10, sale_price=12)
        meta_a = ProductMeta.objects.create(product=prod_a, barcode='8901234567890')
        meta_b = ProductMeta.objects.create(product=prod_b, barcode='8901234567890')
        self.assertEqual(meta_a.created_by_id, self.tenant_a.id)
        self.assertEqual(meta_b.created_by_id, self.tenant_b.id)

        prod_a2 = Product.objects.create(created_by=self.tenant_a, name='Prod A2', price=10, sale_price=12)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ProductMeta.objects.create(product=prod_a2, barcode='8901234567890')

        vend_a = Vendor.objects.create(created_by=self.tenant_a, name='Vendor A')
        vend_b = Vendor.objects.create(created_by=self.tenant_b, name='Vendor B')
        VendorLegalNotice.objects.create(
            created_by=self.tenant_a, vendor=vend_a, notice_number='LN-001',
            period='Q1 2026', statutory_deadline_date=datetime.date(2026, 4, 15),
        )
        VendorLegalNotice.objects.create(
            created_by=self.tenant_b, vendor=vend_b, notice_number='LN-001',
            period='Q1 2026', statutory_deadline_date=datetime.date(2026, 4, 15),
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                VendorLegalNotice.objects.create(
                    created_by=self.tenant_a, vendor=vend_a, notice_number='LN-001',
                    period='Q2 2026', statutory_deadline_date=datetime.date(2026, 7, 15),
                )

    def test_hr_leave_balance_task_query_auto_tenant(self):
        dept = Department.objects.create(tenant=self.tenant_a, name='Ops')
        desig = Designation.objects.create(tenant=self.tenant_a, name='Staff')
        emp = Employee.objects.create(
            tenant=self.tenant_a, full_name='Emp A', date_of_birth=datetime.date(1995, 1, 1),
            date_of_joining=datetime.date(2024, 1, 1), gender='M', employment_type='full_time',
            department=dept, designation=desig, work_state='Karnataka', user=self.emp_user_a,
        )
        lt = LeaveType.objects.create(tenant=self.tenant_a, name='CL', annual_entitlement=12)
        lb = LeaveBalance.objects.create(employee=emp, leave_type=lt, year=2026, balance=12)
        task = EmployeeTask.objects.create(employee=emp, title='Task 1')
        query = EmployeeQuery.objects.create(employee=emp, subject='Q1', message='Hi')
        self.assertEqual(lb.tenant_id, self.tenant_a.id)
        self.assertEqual(task.tenant_id, self.tenant_a.id)
        self.assertEqual(query.tenant_id, self.tenant_a.id)

    def test_middleware_jwt_subscription_and_manager_permission_hardening(self):
        # Free-plan user with JWT Bearer token only (no session) blocked by SubscriptionAccessMiddleware
        free_user = User.objects.create_user(
            username='free_p4@example.com', email='free_p4@example.com', password='Password123!',
            role='admin', subscription_status=SubscriptionStatus.EXPIRED, subscription_tier='FREE',
        )
        token = str(RefreshToken.for_user(free_user).access_token)
        res_sub = self.client.get(
            '/api/inventory/products/',
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        self.assertEqual(res_sub.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(res_sub.json().get('code'), 'plan_locked')

        # Manager with financials='none' blocked from /api/audit/ and /api/billing/advances/
        mgr_token = str(RefreshToken.for_user(self.manager_a).access_token)
        self.assertEqual(
            self.client.get('/api/audit/', HTTP_AUTHORIZATION=f'Bearer {mgr_token}').status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.get('/api/billing/advances/', HTTP_AUTHORIZATION=f'Bearer {mgr_token}').status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_migration_views_and_subscription_endpoints_root_admin_only(self):
        self.client.force_authenticate(user=self.manager_a)
        self.assertEqual(self.client.get(reverse('complete_backup_zip_view')).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(reverse('confirm_plan_payment'), {'order_id': 'ord_1'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(reverse('latest_payment_status')).status_code, status.HTTP_403_FORBIDDEN)

        # Cashfree webhook requires x-webhook-timestamp when signature is required
        with override_settings(CASHFREE_REQUIRE_WEBHOOK_SIGNATURE=True, CASHFREE_WEBHOOK_SECRET='secret'):
            res_wh = self.client.post(
                reverse('cashfree_webhook'),
                {'event': 'PAYMENT_SUCCESS', 'data': {'order': {'order_id': 'ord_1'}}},
                format='json',
                HTTP_X_WEBHOOK_SIGNATURE='dummy',
            )
            self.assertEqual(res_wh.status_code, status.HTTP_200_OK)
            self.assertEqual(res_wh.data.get('reason'), 'missing_timestamp')

    def test_google_login_email_verified_and_profile_hardening(self):
        with patch('requests.get') as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {
                'email': 'unverified@example.com',
                'email_verified': False,
                'aud': '',
            }
            res_g = self.client.post(reverse('google_login'), {'credential': 'tok'}, format='json')
            self.assertEqual(res_g.status_code, status.HTTP_400_BAD_REQUEST)

        # Employee gets redacted billing_profile and cannot update company fields or call profile_setup
        self.tenant_a.bank_account_number = '999888777666'
        self.tenant_a.business_address = '123 MG Road, Bengaluru, Karnataka 560001'
        self.tenant_a.profile_completed = True
        self.tenant_a.save()

        self.client.force_authenticate(user=self.emp_user_a)
        res_prof = self.client.get(reverse('view_profile'))
        self.assertEqual(res_prof.status_code, status.HTTP_200_OK)
        self.assertNotIn('bank_account_number', res_prof.data['billing_profile'])
        self.assertTrue(res_prof.data['profile']['profile_completed'])

        res_upd = self.client.put(reverse('update_profile'), {'business_name': 'Hacked'}, format='json')
        self.assertEqual(res_upd.status_code, status.HTTP_403_FORBIDDEN)

        res_setup = self.client.put(reverse('profile_setup'), {'business_name': 'Hacked'}, format='json')
        self.assertEqual(res_setup.status_code, status.HTTP_403_FORBIDDEN)
