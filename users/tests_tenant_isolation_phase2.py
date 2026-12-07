import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from ai_assistant.services.gemini_service import GeminiService
from ai_assistant.services.invoice_service import enrich_invoice_draft_entities
from billing.models import Customer, SalesInvoice
from hr.models import Department, Designation, Employee
from hr.tasks import send_employee_account_creation_email, send_via_integration
from integration.models import NotificationTemplate
from ledger.models import Account, AccountType, BankStatement, BankStatementLine, GeneralLedgerEntry
from users.models import User


class TenantIsolationPhase2Tests(APITestCase):
    def setUp(self):
        cache.clear()
        self.tenant_a = User.objects.create_user(
            username='p2_owner_a@example.com',
            email='p2_owner_a@example.com',
            password='Password123!',
            business_name='Alpha P2',
            role='admin',
            is_lifetime_free=True,
        )
        self.manager_a = User.objects.create_user(
            username=f"{self.tenant_a.id}:mgr@alpha.com",
            email='mgr@alpha.com',
            password='Password123!',
            role='manager',
            parent=self.tenant_a,
        )
        self.tenant_b = User.objects.create_user(
            username='p2_owner_b@example.com',
            email='p2_owner_b@example.com',
            password='Password123!',
            business_name='Beta P2',
            role='admin',
            is_lifetime_free=True,
        )

    def test_cross_tenant_celery_task_status_blocked(self):
        task_id = str(uuid.uuid4())
        cache.set(f"task_owner:{task_id}", str(self.tenant_a.id), timeout=300)

        # Tenant B gets 404 on billing status, billing download, and inventory status
        self.client.force_authenticate(user=self.tenant_b)
        self.assertEqual(
            self.client.get(reverse('sales_csv_job_status', args=[task_id])).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(reverse('download_sales_csv', args=[task_id])).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(reverse('inventory-csv-job-status', args=[task_id])).status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # Tenant A's manager (active_tenant == tenant_a) CAN access status
        self.client.force_authenticate(user=self.manager_a)
        with patch('billing.csv_views.AsyncResult') as mock_res:
            mock_res.return_value = SimpleNamespace(state='PENDING', ready=lambda: False, result=None)
            res_ok = self.client.get(reverse('sales_csv_job_status', args=[task_id]))
            self.assertEqual(res_ok.status_code, status.HTTP_200_OK)

    def test_ai_assistant_cache_and_rate_limiter_isolation(self):
        service = GeminiService()
        mock_resp = MagicMock()
        mock_resp.text = '{"intent": "view_sales", "entities": {}}'

        with patch.object(service.model, 'generate_content', return_value=mock_resp) as mock_gen:
            r1 = service.parse_command("show sales", context={}, tenant_id=str(self.tenant_a.id))
            r2 = service.parse_command("show sales", context={}, tenant_id=str(self.tenant_b.id))
            self.assertEqual(r1['intent'], 'view_sales')
            self.assertEqual(r2['intent'], 'view_sales')
            # Must NOT share cache across tenants -> called twice
            self.assertEqual(mock_gen.call_count, 2)

            # Tenant A's rate limit exhausted does not block Tenant B
            cache.set(f"tenant:{self.tenant_a.id}:gemini_min", 15, timeout=60)
            r1_limited = service.parse_command("new query", context={}, tenant_id=str(self.tenant_a.id))
            self.assertEqual(r1_limited['intent'], 'error')
            r2_ok = service.parse_command("new query", context={}, tenant_id=str(self.tenant_b.id))
            self.assertEqual(r2_ok['intent'], 'view_sales')

        # Foreign customer_id cleared in enrich_invoice_draft_entities
        cust_b = Customer.objects.create(created_by=self.tenant_b, name='Secret Beta Customer')
        enriched = enrich_invoice_draft_entities(self.tenant_a, {'customer_id': str(cust_b.id)})
        self.assertNotIn('customer_id', enriched)
        self.assertNotIn('customer_name', enriched)

    def test_billing_party_filter_isolation(self):
        # Tenant A has an unlinked invoice with customer_name="Acme"
        SalesInvoice.objects.create(
            created_by=self.tenant_a,
            invoice_number='INV-A-1',
            invoice_date=datetime.date(2025, 1, 15),
            customer_name='Acme',
            total_amount=100,
        )
        # Tenant B has a Customer named "Acme"
        cust_b = Customer.objects.create(created_by=self.tenant_b, name='Acme')

        self.client.force_authenticate(user=self.tenant_a)
        res = self.client.get(reverse('sales_invoice_list_create'), {'customer': str(cust_b.id)})
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        items = res.data if isinstance(res.data, list) else res.data.get('data', res.data.get('results', res.data))
        self.assertEqual(len(items), 0)

    def test_hr_tasks_and_attendance_tenant_scoping(self):
        dept_a = Department.objects.create(tenant=self.tenant_a, name='Sales A')
        desig_a = Designation.objects.create(tenant=self.tenant_a, name='Rep A')
        dept_b = Department.objects.create(tenant=self.tenant_b, name='Sales B')
        desig_b = Designation.objects.create(tenant=self.tenant_b, name='Rep B')

        shared_email = 'dup.hr@company.com'
        emp_a = Employee.objects.create(
            tenant=self.tenant_a, full_name='Emp A', date_of_birth=datetime.date(1995, 1, 1),
            date_of_joining=datetime.date(2024, 1, 1), gender='M', employment_type='full_time',
            department=dept_a, designation=desig_a, work_state='Karnataka', personal_email=shared_email,
        )
        emp_b = Employee.objects.create(
            tenant=self.tenant_b, full_name='Emp B', date_of_birth=datetime.date(1995, 1, 1),
            date_of_joining=datetime.date(2024, 1, 1), gender='F', employment_type='full_time',
            department=dept_b, designation=desig_b, work_state='Karnataka', personal_email=shared_email,
        )

        with patch('hr.tasks.send_async_email_notification.delay') as mock_delay:
            send_via_integration(shared_email, 'Subj', 'Msg', tenant_id=str(self.tenant_b.id))
            mock_delay.assert_called_once()
            self.assertEqual(mock_delay.call_args[0][0], str(self.tenant_b.id))
            self.assertEqual(mock_delay.call_args[0][5], str(emp_b.id))

        with patch('hr.tasks.send_via_integration') as mock_send:
            send_employee_account_creation_email(
                shared_email, 'Emp B', 'pass123', 'Beta P2',
                tenant_id=str(self.tenant_b.id), employee_id=str(emp_b.id),
            )
            mock_send.assert_called_once()
            self.assertEqual(mock_send.call_args.kwargs.get('tenant_id'), str(self.tenant_b.id))

        # Attendance today_status does not match emp_a when manager_a has empty/other email
        self.client.force_authenticate(user=self.manager_a)
        res_att = self.client.get(reverse('attendance-today-status'))
        self.assertEqual(res_att.status_code, status.HTTP_200_OK)
        self.assertFalse(res_att.data['has_profile'])

    def test_integration_and_ledger_active_tenant_scoping(self):
        # Integration NotificationTemplate created by manager_a is owned by tenant_a
        self.client.force_authenticate(user=self.manager_a)
        res_tmpl = self.client.post(reverse('notification-templates'), {
            'name': 'Invoice Email',
            'channel': 'email',
            'event': 'invoice_created',
            'subject': 'Hi',
            'body': 'Body',
        }, format='json')
        self.assertEqual(res_tmpl.status_code, status.HTTP_201_CREATED, res_tmpl.data)
        tmpl = NotificationTemplate.objects.get(id=res_tmpl.data['id'])
        self.assertEqual(tmpl.user_id, self.tenant_a.id)

        # SendCustomEmailView rejects foreign invoice_id
        inv_b = SalesInvoice.objects.create(
            created_by=self.tenant_b,
            invoice_number='INV-B-1',
            invoice_date=datetime.date(2025, 1, 15),
            customer_name='Beta Cust',
            total_amount=50,
        )
        res_email = self.client.post(reverse('send-custom-email'), {
            'recipient': 'x@example.com',
            'body': 'Hello',
            'invoice_id': str(inv_b.id),
        }, format='json')
        self.assertEqual(res_email.status_code, status.HTTP_404_NOT_FOUND)

        # Ledger financial_views & bank_views use active_tenant and block cross-tenant IDs
        cash_a = Account.objects.create(
            created_by=self.tenant_a, code='1001', name='Cash', account_type=AccountType.ASSET
        )
        res_cash = self.client.get(reverse('cashbook'))
        self.assertEqual(res_cash.status_code, status.HTTP_200_OK)
        res_bs = self.client.get(reverse('balance_sheet_account_detail', args=[cash_a.id]))
        self.assertEqual(res_bs.status_code, status.HTTP_200_OK)

        from rest_framework.test import APIRequestFactory, force_authenticate
        from ledger.bank_views import reconcile_line, reconciliation_status

        stmt_b = BankStatement.objects.create(
            uploaded_by=self.tenant_b, bank_name='HDFC', account_number='111', file_name='b.csv'
        )
        line_b = BankStatementLine.objects.create(
            statement=stmt_b, date=datetime.date(2025, 1, 1), description='Secret', debit_amount=10, credit_amount=0
        )
        factory = APIRequestFactory()
        req_status = factory.get('/')
        force_authenticate(req_status, user=self.manager_a)
        self.assertEqual(reconciliation_status(req_status, stmt_b.id).status_code, status.HTTP_404_NOT_FOUND)

        req_rec = factory.post('/', {'entry_id': str(uuid.uuid4())}, format='json')
        force_authenticate(req_rec, user=self.manager_a)
        self.assertEqual(reconcile_line(req_rec, line_b.id).status_code, status.HTTP_404_NOT_FOUND)
