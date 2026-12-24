from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from crm.models_core import Deal, Pipeline, PipelineStage

User = get_user_model()


class Layer4AutomationsTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.tenant = User.objects.create_user(
            username='crm_l4_owner',
            email='owner@l4.test',
            password='TestPassword123!',
            role='admin',
        )
        self.pipeline = Pipeline.objects.create(tenant=self.tenant, name='Sales')
        self.stage = PipelineStage.objects.create(pipeline=self.pipeline, name='Won', order=0)
        self.deal = Deal.objects.create(
            tenant=self.tenant,
            title='Retainer Deal',
            pipeline=self.pipeline,
            stage=self.stage,
            value=Decimal('50000.00'),
        )

    @patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True})
    def test_approval_gated_and_direct_automation_flows(self, _mock_ent):
        self.client.force_authenticate(user=self.tenant)

        # Gated flow pauses at pending_approval until manager approves
        gated = self.client.post(
            '/api/crm/automations/flows/',
            {
                'name': 'Post-Sign Onboarding',
                'trigger_event': 'proposal.signed',
                'requires_approval': True,
                'nodes_json': [
                    {'action': 'create_task', 'title': 'Kickoff call', 'due_hours': 24},
                    {'action': 'log_activity', 'title': 'Onboarding started'},
                ],
            },
            format='json',
        )
        self.assertEqual(gated.status_code, 201)
        run_resp = self.client.post(
            f"/api/crm/automations/flows/{gated.data['id']}/trigger/",
            {'deal_id': str(self.deal.id)},
            format='json',
        )
        self.assertEqual(run_resp.status_code, 201)
        self.assertEqual(run_resp.data['status'], 'pending_approval')

        app = self.client.post(f"/api/crm/automations/runs/{run_resp.data['id']}/approve/")
        self.assertEqual(app.status_code, 200)
        self.assertEqual(app.data['status'], 'completed')
        self.assertEqual(len(app.data['log_json']), 2)
        self.assertIn('task_id', app.data['log_json'][0]['result'])

        # Auto-dispatch on ticket.created
        self.client.post(
            '/api/crm/automations/flows/',
            {
                'name': 'Ticket Follow-up',
                'trigger_event': 'ticket.created',
                'requires_approval': False,
                'nodes_json': [{'action': 'log_activity', 'title': 'Auto-logged ticket event'}],
            },
            format='json',
        )
        t_resp = self.client.post('/api/crm/helpdesk/tickets/', {'subject': 'Auto test'}, format='json')
        self.assertEqual(t_resp.status_code, 201)

        # Referral record lifecycle: pending -> approved -> paid + CSV export
        ref = self.client.post(
            '/api/crm/referrals/',
            {'deal': str(self.deal.id), 'commission_amount': '2500.00'},
            format='json',
        )
        self.assertEqual(ref.status_code, 201)
        appr = self.client.post(f"/api/crm/referrals/{ref.data['id']}/approve/")
        self.assertEqual(appr.status_code, 200)
        self.assertEqual(appr.data['status'], 'approved')
        paid = self.client.post(f"/api/crm/referrals/{ref.data['id']}/mark-paid/")
        self.assertEqual(paid.status_code, 200)
        self.assertEqual(paid.data['status'], 'paid')
        csv_resp = self.client.get('/api/crm/referrals/export-csv/')
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn('TOTAL,2500.00', csv_resp.content.decode('utf-8'))
