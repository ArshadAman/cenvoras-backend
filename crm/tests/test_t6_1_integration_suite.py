from datetime import date, timedelta
from decimal import Decimal

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from crm.models import (
    Account,
    ActivityLog,
    AgencyInvoice,
    AgencyQuote,
    AgencyQuoteItem,
    Contact,
    Deal,
    Pipeline,
    PipelineStage,
    Task,
    WebForm,
)
from crm.tasks import (
    dispatch_task_reminders,
    flag_rotten_deals,
    ingest_webhook_lead_task,
)
from subscription.models import Plan, TenantSubscription
from users.models import User


class CrmTestFixturesMixin:
    def _create_crm_tenant(self, username: str, state: str = 'Maharashtra'):
        user = User.objects.create_user(
            username=username,
            email=f'{username}@cenvora.in',
            password='pw',
            role='admin',
            state=state,
            business_name=f'{username} Agency',
        )
        plan, _ = Plan.objects.get_or_create(
            code='crm_pro_qa',
            defaults={'name': 'CRM Pro QA', 'monthly_price': 1499, 'has_crm': True, 'has_erp': True},
        )
        TenantSubscription.objects.create(
            tenant=user,
            plan=plan,
            status='active',
            has_crm=True,
            has_erp=True,
            current_period_end=timezone.now() + timedelta(days=365),
        )
        client = APIClient()
        client.force_authenticate(user)
        return user, client


class TenantIsolationTests(CrmTestFixturesMixin, TestCase):
    def setUp(self):
        self.tenant_a, self.client_a = self._create_crm_tenant('crm_tenant_a')
        self.tenant_b, self.client_b = self._create_crm_tenant('crm_tenant_b')

        self.pipeline_a = Pipeline.objects.create(tenant=self.tenant_a, name='Sales A', is_default=True)
        self.stage_a = PipelineStage.objects.create(
            pipeline=self.pipeline_a, name='Discovery', order=0, win_probability=20
        )
        self.account_a = Account.objects.create(tenant=self.tenant_a, name='Alpha Corp')
        self.contact_a = Contact.objects.create(
            tenant=self.tenant_a, account=self.account_a, first_name='Riya', last_name='Sharma', email='riya@alpha.in'
        )
        self.deal_a = Deal.objects.create(
            tenant=self.tenant_a,
            pipeline=self.pipeline_a,
            stage=self.stage_a,
            account=self.account_a,
            primary_contact=self.contact_a,
            title='Alpha Retainer',
            value=Decimal('50000.00'),
        )
        self.task_a = Task.objects.create(
            tenant=self.tenant_a,
            title='Follow up Alpha',
            due_at=timezone.now() + timedelta(days=1),
            deal=self.deal_a,
        )
        self.quote_a = AgencyQuote.objects.create(
            tenant=self.tenant_a,
            quote_number='QT-CRM-A01',
            title='Retainer Quote',
            deal=self.deal_a,
            account=self.account_a,
            contact=self.contact_a,
            subtotal=Decimal('10000.00'),
            tax_total=Decimal('1800.00'),
            total_amount=Decimal('11800.00'),
        )
        self.webform_a = WebForm.objects.create(
            tenant=self.tenant_a,
            name='Contact Us A',
            slug='contact-us-a-iso',
            target_pipeline=self.pipeline_a,
        )

    def test_tenant_b_cannot_list_or_access_tenant_a_resources(self):
        list_endpoints = [
            '/api/crm/accounts/',
            '/api/crm/contacts/',
            '/api/crm/deals/',
            '/api/crm/tasks/',
            '/api/crm/quotes/',
            '/api/crm/webforms/',
        ]
        for url in list_endpoints:
            resp = self.client_b.get(url)
            self.assertEqual(resp.status_code, 200, url)
            results = resp.data.get('results', resp.data) if isinstance(resp.data, dict) else resp.data
            self.assertEqual(len(results), 0, f'Tenant B leaked records on {url}')

        detail_endpoints = [
            f'/api/crm/accounts/{self.account_a.id}/',
            f'/api/crm/contacts/{self.contact_a.id}/',
            f'/api/crm/deals/{self.deal_a.id}/',
            f'/api/crm/tasks/{self.task_a.id}/',
            f'/api/crm/quotes/{self.quote_a.id}/',
            f'/api/crm/webforms/{self.webform_a.id}/',
        ]
        for url in detail_endpoints:
            self.assertEqual(self.client_b.get(url).status_code, 404, f'GET {url}')
            self.assertEqual(self.client_b.patch(url, {'name': 'Hacked'}, format='json').status_code, 404, f'PATCH {url}')
            self.assertEqual(self.client_b.delete(url).status_code, 404, f'DELETE {url}')


class QueryBudgetTests(CrmTestFixturesMixin, TestCase):
    def setUp(self):
        self.tenant, self.client = self._create_crm_tenant('crm_perf_tenant')
        self.pipeline = Pipeline.objects.create(tenant=self.tenant, name='Default', is_default=True)
        self.stage = PipelineStage.objects.create(pipeline=self.pipeline, name='Proposal', order=0, win_probability=50)
        for i in range(6):
            acc = Account.objects.create(tenant=self.tenant, name=f'Account {i}')
            con = Contact.objects.create(
                tenant=self.tenant, account=acc, first_name=f'First{i}', email=f'f{i}@example.com'
            )
            Deal.objects.create(
                tenant=self.tenant,
                pipeline=self.pipeline,
                stage=self.stage,
                account=acc,
                primary_contact=con,
                title=f'Deal {i}',
                value=Decimal('25000.00'),
            )

    def test_hot_crm_endpoints_stay_within_query_budgets(self):
        budgets = [
            ('/api/crm/deals/', 12),
            ('/api/crm/contacts/', 12),
            ('/api/crm/accounts/', 10),
            ('/api/crm/analytics/overview/', 14),
        ]
        for url, max_queries in budgets:
            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            self.assertLessEqual(
                len(ctx),
                max_queries,
                f'{url} executed {len(ctx)} queries (budget {max_queries})',
            )


class CeleryTasksIntegrationTests(CrmTestFixturesMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.tenant, _ = self._create_crm_tenant('crm_celery_tenant')
        self.pipeline = Pipeline.objects.create(tenant=self.tenant, name='Inbound', is_default=True)
        self.stage = PipelineStage.objects.create(
            pipeline=self.pipeline, name='New Lead', order=0, win_probability=10, rotten_days=3
        )
        self.webform = WebForm.objects.create(
            tenant=self.tenant,
            name='Inbound Form',
            slug='inbound-qa-form',
            target_type='deal_pipeline',
            target_pipeline=self.pipeline,
        )

    def test_ingest_webhook_lead_task_creates_contact_and_deal_idempotently(self):
        payload = {
            'data': {
                'name': 'Aarav Mehta',
                'phone': '+91 9876543210',
                'email': 'aarav@acme.in',
                'company': 'Acme Digital',
            },
            'utm': {'source': 'google_ads'},
        }
        res1 = ingest_webhook_lead_task(payload, str(self.webform.id), '127.0.0.1')
        self.assertEqual(res1['status'], 'created_crm')
        self.assertEqual(Contact.objects.filter(tenant=self.tenant, email='aarav@acme.in').count(), 1)
        self.assertEqual(Deal.objects.filter(tenant=self.tenant).count(), 1)

        # Second call inside 5-minute window is deduplicated
        res2 = ingest_webhook_lead_task(payload, str(self.webform.id), '127.0.0.1')
        self.assertEqual(res2['status'], 'duplicate_skipped')
        self.assertEqual(Deal.objects.filter(tenant=self.tenant).count(), 1)

    def test_dispatch_task_reminders_and_flag_rotten_deals(self):
        task = Task.objects.create(
            tenant=self.tenant,
            title='Due Soon Task',
            status='pending',
            due_at=timezone.now() + timedelta(minutes=10),
            reminder_15m_sent=False,
        )
        rem_res = dispatch_task_reminders()
        self.assertGreaterEqual(rem_res['reminded'], 1)
        task.refresh_from_db()
        self.assertTrue(task.reminder_15m_sent)

        deal = Deal.objects.create(
            tenant=self.tenant,
            pipeline=self.pipeline,
            stage=self.stage,
            title='Stale Deal',
            value=Decimal('15000.00'),
            last_activity_at=timezone.now() - timedelta(days=5),
            is_rotten=False,
        )
        rotten_res = flag_rotten_deals()
        self.assertGreaterEqual(rotten_res['flagged_rotten'], 1)
        deal.refresh_from_db()
        self.assertTrue(deal.is_rotten)


class BillingFlowIntegrationTests(CrmTestFixturesMixin, TestCase):
    def setUp(self):
        self.tenant, self.client = self._create_crm_tenant('crm_billing_tenant', state='Maharashtra')
        self.account = Account.objects.create(tenant=self.tenant, name='Client Co')
        self.contact = Contact.objects.create(
            tenant=self.tenant, account=self.account, first_name='Neha', email='neha@client.in'
        )
        self.quote = AgencyQuote.objects.create(
            tenant=self.tenant,
            quote_number='QT-CRM-900',
            title='Brand Launch Retainer',
            account=self.account,
            contact=self.contact,
            place_of_supply='Maharashtra',
            subtotal=Decimal('100000.00'),
            tax_total=Decimal('18000.00'),
            total_amount=Decimal('118000.00'),
            status='sent',
        )
        AgencyQuoteItem.objects.create(
            quote=self.quote,
            name='SEO & Performance Retainer',
            sac_code='998314',
            billing_unit='month',
            quantity=Decimal('1.00'),
            unit_price=Decimal('100000.00'),
            discount_percent=Decimal('0.00'),
            gst_rate=Decimal('18.00'),
            tax_amount=Decimal('18000.00'),
            line_total=Decimal('118000.00'),
        )

    def test_public_quote_accept_milestone_invoice_and_payments(self):
        # Public client accepts quote via unauthenticated endpoint
        anon = APIClient()
        resp = anon.post(
            f'/api/crm/public/quotes/{self.quote.public_token}/respond/',
            {'action': 'accept', 'note': 'Approved!'},
            format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.quote.refresh_from_db()
        self.assertEqual(self.quote.status, 'accepted')

        # Convert 50% milestone invoice
        conv_resp = self.client.post(
            f'/api/crm/quotes/{self.quote.id}/convert-to-invoice/',
            {
                'invoice_type': 'milestone_advance',
                'milestone_label': '50% Advance',
                'percentage': '50.00',
                'due_date': (date.today() + timedelta(days=15)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(conv_resp.status_code, 201, conv_resp.data)
        invoice_id = conv_resp.data['id']
        invoice = AgencyInvoice.objects.get(id=invoice_id)
        self.assertEqual(invoice.total_amount, Decimal('59000.00'))
        self.assertEqual(invoice.balance_due, Decimal('59000.00'))

        # Record partial payment -> status becomes partial
        p1 = self.client.post(
            f'/api/crm/invoices/{invoice_id}/record-payment/',
            {'amount': '29000.00', 'payment_date': date.today().isoformat(), 'method': 'upi'},
            format='json',
        )
        self.assertEqual(p1.status_code, 200, p1.data)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'partial')
        self.assertEqual(invoice.balance_due, Decimal('30000.00'))

        # Record remaining balance -> status becomes paid
        p2 = self.client.post(
            f'/api/crm/invoices/{invoice_id}/record-payment/',
            {'amount': '30000.00', 'payment_date': date.today().isoformat(), 'method': 'bank_transfer'},
            format='json',
        )
        self.assertEqual(p2.status_code, 200, p2.data)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'paid')
        self.assertEqual(invoice.balance_due, Decimal('0.00'))
