from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from hr.models import Department
from lead_ops.models import EmployeeGroup, Lead, LeadCampaign, LeadImportBatch
from subscription.models import Plan, TenantSubscription
from users.models import User


class CsvImportSafetyAndRollbackTests(TestCase):
    def setUp(self):
        self.tenant = User.objects.create_user(
            username='r2_tenant', email='r2@cenvora.in', password='pw', role='admin'
        )
        plan, _ = Plan.objects.get_or_create(
            code='r2_bundle',
            defaults={'name': 'R2 Bundle', 'monthly_price': 1999, 'has_crm': True, 'has_erp': True},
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
            tenant=self.tenant, name='Inbound', department=self.dept, manager=self.tenant
        )
        self.campaign = LeadCampaign.objects.create(
            tenant=self.tenant, group=self.group, name='CSV Safety Campaign'
        )
        # Pre-existing lead to test duplicate handling
        Lead.objects.create(
            tenant=self.tenant,
            campaign=self.campaign,
            name='Existing Lead',
            phone='9876543210',
            email='existing@acme.in',
        )

    def _csv_file(self):
        content = (
            'Name,Phone,Email,Company\n'
            'Aarav One,9811111111,aarav@one.in,One Co\n'
            'Dup Lead,9876543210,existing@acme.in,Dup Co\n'
            ',9822222222,noname@bad.in,Bad Co\n'
            'Bad Email,9833333333,not-an-email,Bad Co\n'
        ).encode('utf-8')
        return SimpleUploadedFile('leads.csv', content, content_type='text/csv')

    def test_preview_commit_error_csv_and_rollback(self):
        # 1. Preview with skip policy
        prev = self.client.post(
            f'/api/lead-ops/campaigns/{self.campaign.id}/import-preview/',
            {'file': self._csv_file(), 'duplicate_policy': 'skip'},
            format='multipart',
        )
        self.assertEqual(prev.status_code, 200, prev.data)
        self.assertEqual(prev.data['total_rows'], 4)
        self.assertEqual(prev.data['valid_new_count'], 1)
        self.assertEqual(prev.data['duplicate_count'], 1)
        self.assertEqual(prev.data['error_count'], 2)

        # 2. Commit
        comm = self.client.post(
            f'/api/lead-ops/campaigns/{self.campaign.id}/import-commit/',
            {'file': self._csv_file(), 'duplicate_policy': 'skip'},
            format='multipart',
        )
        self.assertEqual(comm.status_code, 201, comm.data)
        batch_id = comm.data['batch_id']
        self.assertEqual(comm.data['created_count'], 1)
        self.assertEqual(comm.data['skipped_duplicates'], 1)
        self.assertEqual(comm.data['error_count'], 2)
        self.assertTrue(LeadImportBatch.objects.filter(id=batch_id).exists())

        # 3. Download error CSV
        err_csv = self.client.get(
            f'/api/lead-ops/campaigns/{self.campaign.id}/import-batches/{batch_id}/errors-csv/'
        )
        self.assertEqual(err_csv.status_code, 200)
        self.assertIn('Missing required field: name', err_csv.content.decode('utf-8'))

        # 4. Rollback removes uncalled lead from batch
        rb = self.client.post(
            f'/api/lead-ops/campaigns/{self.campaign.id}/import-batches/{batch_id}/rollback/',
            {},
            format='json',
        )
        self.assertEqual(rb.status_code, 200, rb.data)
        self.assertEqual(rb.data['deleted_count'], 1)
        self.assertEqual(rb.data['status'], 'rolled_back')
        self.assertEqual(Lead.objects.filter(campaign=self.campaign).count(), 1)
