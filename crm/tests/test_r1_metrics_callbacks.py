from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from crm.models import ActivityLog, Task
from hr.models import Department
from lead_ops.models import EmployeeGroup, Lead, LeadCampaign
from subscription.models import Plan, TenantSubscription
from users.models import User


class MetricsAndCallbackTraceabilityTests(TestCase):
    def setUp(self):
        self.tenant = User.objects.create_user(
            username='r1_tenant', email='r1@cenvora.in', password='pw', role='admin'
        )
        plan, _ = Plan.objects.get_or_create(
            code='r1_bundle',
            defaults={'name': 'R1 Bundle', 'monthly_price': 1999, 'has_crm': True, 'has_erp': True},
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

        self.dept = Department.objects.create(tenant=self.tenant, name='Sales')
        self.group = EmployeeGroup.objects.create(
            tenant=self.tenant, name='Outbound Team', department=self.dept, manager=self.tenant
        )
        self.campaign = LeadCampaign.objects.create(
            tenant=self.tenant, group=self.group, name='Q4 Cold Outreach'
        )
        self.lead = Lead.objects.create(
            tenant=self.tenant,
            campaign=self.campaign,
            name='Karan Verma',
            phone='9876543210',
        )

    def test_callback_call_log_auto_creates_linked_crm_task_and_reconciles_metrics(self):
        # Log two call attempts on the same lead: first no_answer, then callback
        r1 = self.client.post(
            f'/api/lead-ops/leads/{self.lead.id}/log-call/',
            {'outcome': 'no_answer', 'notes': 'Ring no answer'},
            format='json',
        )
        self.assertEqual(r1.status_code, 200, r1.data)

        cb_time = (timezone.now() + timedelta(hours=6)).isoformat()
        r2 = self.client.post(
            f'/api/lead-ops/leads/{self.lead.id}/log-call/',
            {'outcome': 'callback', 'notes': 'Call back at 5 PM', 'callback_at': cb_time},
            format='json',
        )
        self.assertEqual(r2.status_code, 200, r2.data)

        # Verify linked Task & ActivityLog created
        task = Task.objects.filter(tenant=self.tenant, lead=self.lead, task_type='callback').first()
        self.assertIsNotNone(task)
        self.assertIsNotNone(task.source_call_log_id)
        self.assertIn('Karan Verma', task.title)
        self.assertTrue(ActivityLog.objects.filter(tenant=self.tenant, lead=self.lead, activity_type='task').exists())

        # Verify Smart Dashboard separates call_dispositions (2 attempts) vs unique_lead_dispositions (1 lead)
        dash = self.client.get('/api/crm/analytics/overview/?refresh=1')
        self.assertEqual(dash.status_code, 200)
        self.assertIn('metric_definitions', dash.data)
        call_total = sum(d['count'] for d in dash.data['call_dispositions'])
        unique_total = sum(d['count'] for d in dash.data['unique_lead_dispositions'])
        self.assertEqual(call_total, 2)
        self.assertEqual(unique_total, 1)
