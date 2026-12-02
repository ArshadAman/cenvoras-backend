from datetime import date, timedelta
from django.test import TestCase
from rest_framework.test import APIClient

from audit_log.models import AuditLog
from subscription.models import Plan, TenantSubscription
from users.models import User


class AuditLogApiTests(TestCase):
    def setUp(self):
        self.tenant = User.objects.create_user(
            username='audit_owner',
            email='owner@cenvora.in',
            password='pw',
            role='admin',
        )
        self.other = User.objects.create_user(
            username='other_owner',
            email='other@cenvora.in',
            password='pw',
            role='admin',
        )
        plan, _ = Plan.objects.get_or_create(code='pro', defaults={'name': 'Pro', 'monthly_price': 0})
        TenantSubscription.objects.create(
            tenant=self.tenant,
            plan=plan,
            status='active',
            current_period_end=date.today() + timedelta(days=365),
        )
        self.client = APIClient()
        self.client.force_authenticate(self.tenant)

        for i in range(18):
            AuditLog.objects.create(
                tenant=self.tenant,
                user=self.tenant,
                user_email='owner@cenvora.in',
                action='CREATE' if i % 2 == 0 else 'UPDATE',
                model_name='StockTransfer' if i < 10 else 'SalesInvoice',
                object_id=f'obj-{i}',
                object_repr=f'Event {i}',
                changes={'note': f'change {i}'},
                ip_address='2409:40e2:155:d9b6:3c30:3dac:af2b:4604',
            )
        AuditLog.objects.create(
            tenant=self.tenant,
            user=self.tenant,
            user_email='staff@cenvora.in',
            action='UPDATE',
            model_name='StockPoint',
            object_id='sp-1',
            object_repr='Internal StockPoint',
            changes={'quantity': {'old': 10, 'new': 9}},
        )
        AuditLog.objects.create(
            tenant=self.other,
            user=self.other,
            user_email='other@cenvora.in',
            action='DELETE',
            model_name='Product',
            object_id='other-1',
            object_repr='Other Tenant Product',
        )

    def test_pagination_and_technical_exclusion_default(self):
        res = self.client.get('/api/audit/logs/?page=1&page_size=10')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['count'], 18)
        self.assertEqual(res.data['total_pages'], 2)
        self.assertEqual(len(res.data['results']), 10)

        res_tech = self.client.get('/api/audit/logs/?include_technical=true&page_size=50')
        self.assertEqual(res_tech.status_code, 200)
        self.assertEqual(res_tech.data['count'], 19)

    def test_filters_category_action_search_and_facets(self):
        res_cat = self.client.get('/api/audit/logs/?category=inventory&action=CREATE')
        self.assertEqual(res_cat.status_code, 200)
        self.assertEqual(res_cat.data['count'], 5)

        res_search = self.client.get('/api/audit/logs/?search=Event%2017')
        self.assertEqual(res_search.status_code, 200)
        self.assertEqual(res_search.data['count'], 1)

        res_facets = self.client.get('/api/audit/logs/facets/')
        self.assertEqual(res_facets.status_code, 200)
        self.assertIn('StockTransfer', res_facets.data['model_names'])
        self.assertNotIn('Product', res_facets.data['model_names'])
        self.assertIn('owner@cenvora.in', res_facets.data['users'])
        self.assertNotIn('other@cenvora.in', res_facets.data['users'])
