import datetime
import io
from unittest.mock import patch

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from hr.models import Department, Designation, Employee
from lead_ops.models import (
    EmployeeGroup,
    GroupActivityLog,
    Lead,
    LeadCallLog,
    LeadCampaign,
)
from users.models import User


class LeadOpsTests(APITestCase):
    def setUp(self):
        self.email_patcher1 = patch('hr.tasks.send_employee_account_creation_email.delay')
        self.email_patcher2 = patch('hr.tasks.send_employee_account_creation_email')
        self.email_patcher1.start()
        self.email_patcher2.start()

        # Tenant 1 & team
        self.tenant1 = User.objects.create_user(
            username='t1_admin',
            email='t1_admin@example.com',
            password='pass',
            business_name='Tenant One',
            role='admin',
        )
        self.manager1 = User.objects.create_user(
            username='t1_manager',
            email='t1_mgr@example.com',
            password='pass',
            parent=self.tenant1,
            role='manager',
        )
        self.hr1 = User.objects.create_user(
            username='t1_hr',
            email='t1_hr@example.com',
            password='pass',
            parent=self.tenant1,
            role='hr',
        )
        self.emp_user1 = User.objects.create_user(
            username='emp1@example.com',
            email='emp1@example.com',
            password='pass',
            parent=self.tenant1,
            role='employee',
        )
        self.emp_user2 = User.objects.create_user(
            username='emp2@example.com',
            email='emp2@example.com',
            password='pass',
            parent=self.tenant1,
            role='employee',
        )
        self.emp_user3 = User.objects.create_user(
            username='emp3@example.com',
            email='emp3@example.com',
            password='pass',
            parent=self.tenant1,
            role='employee',
        )

        # Tenant 2
        self.tenant2 = User.objects.create_user(
            username='t2_admin',
            email='t2_admin@example.com',
            password='pass',
            business_name='Tenant Two',
            role='admin',
        )

        self.dept_sales = Department.objects.create(
            tenant=self.tenant1, name='Inside Sales', lead_ops_enabled=True
        )
        self.dept_ops = Department.objects.create(
            tenant=self.tenant1, name='Backoffice', lead_ops_enabled=False
        )
        self.desig = Designation.objects.create(tenant=self.tenant1, name='Executive')

        self.emp1 = self._make_emp(self.tenant1, self.dept_sales, 'Alice Caller', self.emp_user1, 'emp1@example.com')
        self.emp2 = self._make_emp(self.tenant1, self.dept_sales, 'Bob Caller', self.emp_user2, 'emp2@example.com')
        self.emp3_outsider = self._make_emp(self.tenant1, self.dept_ops, 'Charlie Outsider', self.emp_user3, 'emp3@example.com')
        self.emp_no_user = self._make_emp(self.tenant1, self.dept_sales, 'No Login Emp', None, 'nologin@example.com')
        self.emp_inactive = self._make_emp(
            self.tenant1, self.dept_sales, 'Inactive Emp',
            User.objects.create_user(
                username='inactive@example.com',
                email='inactive@example.com',
                password='pass',
                parent=self.tenant1,
                role='employee',
            ),
            'inactive@example.com',
            emp_status='inactive',
        )

    def tearDown(self):
        self.email_patcher1.stop()
        self.email_patcher2.stop()

    def _make_emp(self, tenant, dept, full_name, user, email, emp_status='active'):
        return Employee.objects.create(
            tenant=tenant,
            full_name=full_name,
            date_of_birth=datetime.date(1995, 1, 1),
            date_of_joining=datetime.date(2024, 1, 1),
            gender='M',
            employment_type='full_time',
            department=dept,
            designation=self.desig,
            work_state='Karnataka',
            status=emp_status,
            personal_email=email,
            user=user,
        )

    def test_department_lead_ops_flag_and_create_portal_login(self):
        self.client.force_authenticate(user=self.manager1)
        dept_url = reverse('department-detail', args=[self.dept_ops.id])
        res = self.client.patch(dept_url, {'lead_ops_enabled': True}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.data['lead_ops_enabled'])

        # Employee cannot create portal login
        self.client.force_authenticate(user=self.emp_user1)
        login_url = reverse('employee-create-portal-login', args=[self.emp_no_user.id])
        res_forbidden = self.client.post(login_url, {}, format='json')
        self.assertEqual(res_forbidden.status_code, status.HTTP_403_FORBIDDEN)

        # Manager creates portal login for emp_no_user
        self.client.force_authenticate(user=self.manager1)
        res_ok = self.client.post(login_url, {}, format='json')
        self.assertEqual(res_ok.status_code, status.HTTP_201_CREATED)
        self.emp_no_user.refresh_from_db()
        self.assertIsNotNone(self.emp_no_user.user)
        self.assertEqual(self.emp_no_user.user.role, 'employee')
        self.assertEqual(self.emp_no_user.user.active_tenant.id, self.tenant1.id)

        # Calling again fails with 400
        res_dup = self.client.post(login_url, {}, format='json')
        self.assertEqual(res_dup.status_code, status.HTTP_400_BAD_REQUEST)

    def test_active_tenant_isolation_and_employee_validation(self):
        self.client.force_authenticate(user=self.manager1)
        groups_url = reverse('lead-ops-group-list')
        res = self.client.post(groups_url, {
            'department': str(self.dept_sales.id),
            'name': 'Alpha Team',
            'member_ids': [str(self.emp1.id), str(self.emp2.id)],
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        group_id = res.data['id']
        group = EmployeeGroup.objects.get(id=group_id)
        self.assertEqual(group.tenant_id, self.tenant1.id)
        self.assertEqual(group.manager_id, self.manager1.id)

        # Inactive or no-login employee rejected
        res_bad = self.client.post(groups_url, {
            'department': str(self.dept_sales.id),
            'name': 'Bad Team',
            'member_ids': [str(self.emp_no_user.id)],
        }, format='json')
        self.assertEqual(res_bad.status_code, status.HTTP_400_BAD_REQUEST)

        res_inactive = self.client.post(groups_url, {
            'department': str(self.dept_sales.id),
            'name': 'Inactive Team',
            'member_ids': [str(self.emp_inactive.id)],
        }, format='json')
        self.assertEqual(res_inactive.status_code, status.HTTP_400_BAD_REQUEST)

        # Tenant 2 cannot see Tenant 1's group
        self.client.force_authenticate(user=self.tenant2)
        res_t2 = self.client.get(reverse('lead-ops-group-detail', args=[group_id]))
        self.assertEqual(res_t2.status_code, status.HTTP_404_NOT_FOUND)

    def test_coordinator_swap_and_rbac_enforcement(self):
        group = EmployeeGroup.objects.create(
            tenant=self.tenant1,
            department=self.dept_sales,
            name='Swap Team',
            manager=self.manager1,
        )
        group.members.add(self.emp1, self.emp2)

        # Manager sets emp1 as coordinator
        self.client.force_authenticate(user=self.manager1)
        set_coord_url = reverse('lead-ops-group-set-coordinator', args=[group.id])
        res = self.client.post(set_coord_url, {'employee_id': str(self.emp1.id)}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        group.refresh_from_db()
        self.assertEqual(group.coordinator_id, self.emp1.id)

        # Coordinator cannot change group manager or update group
        self.client.force_authenticate(user=self.emp_user1)
        res_edit_group = self.client.patch(
            reverse('lead-ops-group-detail', args=[group.id]),
            {'name': 'Hacked Name'},
            format='json',
        )
        self.assertEqual(res_edit_group.status_code, status.HTTP_403_FORBIDDEN)

        # Manager cannot change group.manager to someone else (Admin/HR only)
        self.client.force_authenticate(user=self.manager1)
        res_mgr_swap = self.client.patch(
            reverse('lead-ops-group-detail', args=[group.id]),
            {'manager': str(self.hr1.id)},
            format='json',
        )
        self.assertEqual(res_mgr_swap.status_code, status.HTTP_403_FORBIDDEN)

        # Coordinator emp1 CAN create a campaign
        self.client.force_authenticate(user=self.emp_user1)
        res_camp = self.client.post(reverse('lead-ops-campaign-list'), {
            'group': str(group.id),
            'name': 'Q1 Outbound',
        }, format='json')
        self.assertEqual(res_camp.status_code, status.HTTP_201_CREATED)

        # Manager swaps coordinator from emp1 to emp2
        self.client.force_authenticate(user=self.manager1)
        res_swap = self.client.post(set_coord_url, {'employee_id': str(self.emp2.id)}, format='json')
        self.assertEqual(res_swap.status_code, status.HTTP_200_OK)

        # Old coordinator emp1 immediately loses coordinator permissions
        self.client.force_authenticate(user=self.emp_user1)
        res_camp_denied = self.client.post(reverse('lead-ops-campaign-list'), {
            'group': str(group.id),
            'name': 'Unauthorized Q2',
        }, format='json')
        self.assertEqual(res_camp_denied.status_code, status.HTTP_403_FORBIDDEN)

        # GroupActivityLog preserved both coordinator assignments
        self.assertEqual(
            GroupActivityLog.objects.filter(group=group, action='coordinator_assigned').count(),
            2,
        )

    def test_manager_override_and_lock_enforcement(self):
        group = EmployeeGroup.objects.create(
            tenant=self.tenant1,
            department=self.dept_sales,
            name='Lock Team',
            manager=self.manager1,
            coordinator=self.emp1,
        )
        group.members.add(self.emp1, self.emp2)
        campaign = LeadCampaign.objects.create(
            tenant=self.tenant1,
            group=group,
            name='Lock Campaign',
            created_by=self.emp_user1,
            updated_by=self.emp_user1,
        )
        lead = Lead.objects.create(
            tenant=self.tenant1,
            campaign=campaign,
            name='Acme Lead',
            phone='9876543210',
            created_by=self.emp_user1,
            updated_by=self.emp_user1,
        )

        # Manager overrides Coordinator's lead -> logged as manager_override
        self.client.force_authenticate(user=self.manager1)
        res_override = self.client.patch(
            reverse('lead-ops-lead-detail', args=[lead.id]),
            {'name': 'Acme Corp Updated'},
            format='json',
        )
        self.assertEqual(res_override.status_code, status.HTTP_200_OK)
        self.assertTrue(
            GroupActivityLog.objects.filter(group=group, lead=lead, action='manager_override').exists()
        )

        # Manager locks the lead
        res_lock = self.client.post(reverse('lead-ops-lead-toggle-lock', args=[lead.id]), {}, format='json')
        self.assertEqual(res_lock.status_code, status.HTTP_200_OK)
        self.assertTrue(res_lock.data['locked_by_manager'])

        # Coordinator cannot edit locked lead
        self.client.force_authenticate(user=self.emp_user1)
        res_coord_edit = self.client.patch(
            reverse('lead-ops-lead-detail', args=[lead.id]),
            {'name': 'Should Fail'},
            format='json',
        )
        self.assertEqual(res_coord_edit.status_code, status.HTTP_403_FORBIDDEN)

        # Coordinator cannot toggle lock
        res_coord_lock = self.client.post(reverse('lead-ops-lead-toggle-lock', args=[lead.id]), {}, format='json')
        self.assertEqual(res_coord_lock.status_code, status.HTTP_403_FORBIDDEN)

    def test_completed_lead_count_and_paginated_metric_filters_across_campaigns(self):
        group = EmployeeGroup.objects.create(
            tenant=self.tenant1,
            department=self.dept_sales,
            name='Metric Team',
            manager=self.manager1,
            coordinator=self.emp1,
        )
        group.members.add(self.emp1)
        campaign_one = LeadCampaign.objects.create(
            tenant=self.tenant1,
            group=group,
            name='Metric Campaign One',
        )
        campaign_two = LeadCampaign.objects.create(
            tenant=self.tenant1,
            group=group,
            name='Metric Campaign Two',
        )
        campaign_outside_scope = LeadCampaign.objects.create(
            tenant=self.tenant1,
            group=group,
            name='Outside Selected Campaigns',
        )

        completed_called = Lead.objects.create(
            tenant=self.tenant1,
            campaign=campaign_one,
            name='Completed Called',
            status='completed',
            called_at=timezone.now(),
        )
        Lead.objects.create(
            tenant=self.tenant1,
            campaign=campaign_one,
            name='Approved',
            status='approved',
        )
        Lead.objects.create(
            tenant=self.tenant1,
            campaign=campaign_two,
            name='In Stages Called',
            status='in_stages',
            called_at=timezone.now(),
        )
        Lead.objects.create(
            tenant=self.tenant1,
            campaign=campaign_two,
            name='Completed Not Called',
            status='completed',
        )
        Lead.objects.create(
            tenant=self.tenant1,
            campaign=campaign_two,
            name='Dropped Called',
            status='dropped',
            called_at=timezone.now(),
        )
        Lead.objects.create(
            tenant=self.tenant1,
            campaign=campaign_outside_scope,
            name='Outside Scope Completed',
            status='completed',
        )

        self.client.force_authenticate(user=self.manager1)
        campaign_response = self.client.get(
            reverse('lead-ops-campaign-detail', args=[campaign_one.id])
        )
        self.assertEqual(campaign_response.status_code, status.HTTP_200_OK)
        self.assertEqual(campaign_response.data['completed_leads_count'], 1)

        campaign_ids = f'{campaign_one.id},{campaign_two.id}'
        leads_url = reverse('lead-ops-lead-list')

        closed_response = self.client.get(
            leads_url,
            {'campaign_ids': campaign_ids, 'metric': 'closed', 'page_size': 1},
        )
        self.assertEqual(closed_response.status_code, status.HTTP_200_OK)
        self.assertEqual(closed_response.data['count'], 2)
        self.assertEqual(closed_response.data['total_pages'], 2)
        self.assertEqual(closed_response.data['results'][0]['status'], 'completed')

        called_response = self.client.get(
            leads_url,
            {'campaign_ids': campaign_ids, 'metric': 'called'},
        )
        self.assertEqual(called_response.data['count'], 3)

        approved_response = self.client.get(
            leads_url,
            {'campaign_ids': campaign_ids, 'metric': 'approved'},
        )
        self.assertEqual(approved_response.data['count'], 4)

        total_response = self.client.get(
            leads_url,
            {'campaign_ids': campaign_ids, 'metric': 'total'},
        )
        self.assertEqual(total_response.data['count'], 5)

        invalid_response = self.client.get(
            leads_url,
            {'campaign_ids': 'not-a-campaign-id', 'metric': 'closed'},
        )
        self.assertEqual(invalid_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('campaign_ids', invalid_response.data)

    def test_excel_and_csv_import_and_auto_distribute(self):
        group = EmployeeGroup.objects.create(
            tenant=self.tenant1,
            department=self.dept_sales,
            name='Import Team',
            manager=self.manager1,
            coordinator=self.emp1,
        )
        group.members.add(self.emp1, self.emp2)
        campaign = LeadCampaign.objects.create(
            tenant=self.tenant1,
            group=group,
            name='Import Campaign',
        )

        self.client.force_authenticate(user=self.emp_user1)

        # 1. Template download
        res_tmpl = self.client.get(reverse('lead-ops-campaign-import-template', args=[campaign.id]))
        self.assertEqual(res_tmpl.status_code, status.HTTP_200_OK)
        wb = openpyxl.load_workbook(io.BytesIO(res_tmpl.content))
        self.assertIn('Leads Template', wb.sheetnames)

        # 2. CSV preview + commit (with duplicate, invalid email, missing name, extra column)
        csv_content = (
            "Full Name,Mobile,Email,Company,City\n"
            "Lead A,9990001111,leada@example.com,Alpha,Bengaluru\n"
            "Lead B,9990002222,leadb@example.com,Beta,Mumbai\n"
            "Lead A Dup,9990001111,dup@example.com,Alpha,Delhi\n"
            ",9990003333,noname@example.com,Gamma,Pune\n"
            "Bad Email,9990004444,not-an-email,Delta,Chennai\n"
        ).encode('utf-8')
        csv_file = SimpleUploadedFile('leads.csv', csv_content, content_type='text/csv')
        res_prev = self.client.post(
            reverse('lead-ops-campaign-import-preview', args=[campaign.id]),
            {'file': csv_file},
            format='multipart',
        )
        self.assertEqual(res_prev.status_code, status.HTTP_200_OK)
        self.assertEqual(res_prev.data['mapping']['name'], 'Full Name')
        self.assertEqual(res_prev.data['mapping']['phone'], 'Mobile')
        self.assertIn('City', res_prev.data['unmapped_columns'])

        csv_file2 = SimpleUploadedFile('leads.csv', csv_content, content_type='text/csv')
        res_commit = self.client.post(
            reverse('lead-ops-campaign-import-commit', args=[campaign.id]),
            {'file': csv_file2},
            format='multipart',
        )
        self.assertEqual(res_commit.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res_commit.data['created_count'], 2)
        self.assertEqual(res_commit.data['skipped_duplicates'], 1)
        self.assertEqual(res_commit.data['error_count'], 2)

        lead_a = Lead.objects.get(campaign=campaign, name='Lead A')
        self.assertEqual(lead_a.metadata.get('City'), 'Bengaluru')

        # 3. Round-robin auto-distribute across active members (emp1, emp2)
        res_dist = self.client.post(
            reverse('lead-ops-lead-auto-distribute'),
            {'campaign_id': str(campaign.id)},
            format='json',
        )
        self.assertEqual(res_dist.status_code, status.HTTP_200_OK)
        self.assertEqual(res_dist.data['distributed_count'], 2)
        self.assertEqual(Lead.objects.filter(campaign=campaign, assigned_caller=self.emp1).count(), 1)
        self.assertEqual(Lead.objects.filter(campaign=campaign, assigned_caller=self.emp2).count(), 1)

    def test_call_logs_soft_cap_and_stage_progression(self):
        group = EmployeeGroup.objects.create(
            tenant=self.tenant1,
            department=self.dept_sales,
            name='Pipeline Team',
            manager=self.manager1,
            coordinator=self.emp1,
        )
        group.members.add(self.emp1, self.emp2)
        campaign = LeadCampaign.objects.create(
            tenant=self.tenant1,
            group=group,
            name='Cap Campaign',
            target_cold_calls=150,
            target_approvals=1,
        )
        lead1 = Lead.objects.create(tenant=self.tenant1, campaign=campaign, name='Prospect 1', assigned_caller=self.emp2)
        lead2 = Lead.objects.create(tenant=self.tenant1, campaign=campaign, name='Prospect 2', assigned_caller=self.emp2)

        # Employee emp2 logs 3 repeat callbacks on lead1
        self.client.force_authenticate(user=self.emp_user2)
        log_url = reverse('lead-ops-lead-log-call', args=[lead1.id])
        self.client.post(log_url, {'outcome': 'no_answer', 'notes': 'Attempt 1'}, format='json')
        self.client.post(log_url, {'outcome': 'callback', 'notes': 'Attempt 2'}, format='json')
        self.client.post(log_url, {'outcome': 'interested', 'notes': 'Ready'}, format='json')

        self.assertEqual(LeadCallLog.objects.filter(lead=lead1).count(), 3)
        res_camp = self.client.get(reverse('lead-ops-campaign-detail', args=[campaign.id]))
        self.assertEqual(res_camp.data['calls_done'], 1)  # Unique leads called
        self.assertEqual(res_camp.data['total_call_attempts'], 3)

        # Submit both for approval
        self.client.post(reverse('lead-ops-lead-submit-approval', args=[lead1.id]), {}, format='json')
        self.client.force_authenticate(user=self.emp_user1)
        self.client.post(reverse('lead-ops-lead-submit-approval', args=[lead2.id]), {}, format='json')

        # Coordinator approves lead1 (hits target_approvals=1)
        res_app1 = self.client.post(reverse('lead-ops-lead-approve', args=[lead1.id]), {}, format='json')
        self.assertEqual(res_app1.status_code, status.HTTP_200_OK)
        self.assertEqual(res_app1.data['status'], 'in_stages')
        self.assertEqual(len(res_app1.data['stages']), 4)

        # Coordinator tries to approve lead2 beyond target_approvals -> blocked with 403 soft_cap_reached
        res_app2_blocked = self.client.post(reverse('lead-ops-lead-approve', args=[lead2.id]), {}, format='json')
        self.assertEqual(res_app2_blocked.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(res_app2_blocked.data['soft_cap_reached'])

        # Manager overrides soft cap and approves lead2
        self.client.force_authenticate(user=self.manager1)
        res_app2_mgr = self.client.post(reverse('lead-ops-lead-approve', args=[lead2.id]), {}, format='json')
        self.assertEqual(res_app2_mgr.status_code, status.HTTP_200_OK)
        self.assertTrue(res_app2_mgr.data['soft_cap_warning'])

        # Closer emp2 completes all 4 stages on lead1 -> lead1 status becomes 'completed'
        self.client.force_authenticate(user=self.emp_user2)
        stage_url = reverse('lead-ops-lead-update-stage', args=[lead1.id])
        for st in res_app1.data['stages']:
            res_st = self.client.post(stage_url, {'stage_id': st['id'], 'status': 'completed'}, format='json')
            self.assertEqual(res_st.status_code, status.HTTP_200_OK)
        lead1.refresh_from_db()
        self.assertEqual(lead1.status, 'completed')

    def test_employee_portal_gating(self):
        group = EmployeeGroup.objects.create(
            tenant=self.tenant1,
            department=self.dept_sales,
            name='Portal Team',
            manager=self.manager1,
            coordinator=self.emp1,
        )
        group.members.add(self.emp1)

        portal_url = reverse('lead-ops-my-portal')

        # Coordinator emp1 (lead_ops_enabled dept + group) has access & coordinator=True
        self.client.force_authenticate(user=self.emp_user1)
        res1 = self.client.get(portal_url)
        self.assertEqual(res1.status_code, status.HTTP_200_OK)
        self.assertTrue(res1.data['has_access'])
        self.assertTrue(res1.data['is_coordinator'])

        # Outsider emp3 (Backoffice dept lead_ops_enabled=False, no group) has access=False
        self.client.force_authenticate(user=self.emp_user3)
        res3 = self.client.get(portal_url)
        self.assertEqual(res3.status_code, status.HTTP_200_OK)
        self.assertFalse(res3.data['has_access'])

        # Outsider blocked from lead-ops API
        res_api_blocked = self.client.get(reverse('lead-ops-lead-list'))
        self.assertEqual(res_api_blocked.status_code, status.HTTP_403_FORBIDDEN)

    def test_lead_status_readonly_locked_import_and_group_membership_checks(self):
        group = EmployeeGroup.objects.create(
            tenant=self.tenant1,
            department=self.dept_sales,
            name='Security Team',
            manager=self.manager1,
            coordinator=self.emp1,
        )
        group.members.add(self.emp1)  # emp2 is NOT in this group
        campaign = LeadCampaign.objects.create(
            tenant=self.tenant1,
            group=group,
            name='Security Campaign',
            locked_by_manager=True,
        )
        lead = Lead.objects.create(
            tenant=self.tenant1,
            campaign=campaign,
            name='Test Prospect',
            status='new',
        )

        # 1. Lead.status is read-only on PATCH
        self.client.force_authenticate(user=self.emp_user1)
        res_patch = self.client.patch(
            reverse('lead-ops-lead-detail', args=[lead.id]),
            {'name': 'Updated Prospect', 'status': 'approved'},
            format='json',
        )
        self.assertEqual(res_patch.status_code, status.HTTP_200_OK)
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'new')

        # 2. Coordinator blocked from import_commit when campaign.locked_by_manager=True
        csv_content = b"Name,Phone\nNew Lead,9991112222\n"
        csv_file = SimpleUploadedFile('locked.csv', csv_content, content_type='text/csv')
        res_import_locked = self.client.post(
            reverse('lead-ops-campaign-import-commit', args=[campaign.id]),
            {'file': csv_file},
            format='multipart',
        )
        self.assertEqual(res_import_locked.status_code, status.HTTP_403_FORBIDDEN)

        # 3. bulk_assign, approve, reassign_closer reject emp2 (not in campaign group)
        res_bulk = self.client.post(reverse('lead-ops-lead-bulk-assign'), {
            'lead_ids': [str(lead.id)],
            'employee_id': str(self.emp2.id),
        }, format='json')
        self.assertEqual(res_bulk.status_code, status.HTTP_400_BAD_REQUEST)

        res_app = self.client.post(reverse('lead-ops-lead-approve', args=[lead.id]), {
            'closer_id': str(self.emp2.id),
        }, format='json')
        self.assertEqual(res_app.status_code, status.HTTP_400_BAD_REQUEST)

        res_reassign = self.client.post(reverse('lead-ops-lead-reassign-closer', args=[lead.id]), {
            'employee_id': str(self.emp2.id),
        }, format='json')
        self.assertEqual(res_reassign.status_code, status.HTTP_400_BAD_REQUEST)

    def test_auto_portal_login_on_update_and_password_reset(self):
        # Create employee without email (no user yet)
        emp_no_login = Employee.objects.create(
            tenant=self.tenant1,
            employee_code='EMP-NOEMAIL',
            full_name='No Email Emp',
            date_of_birth='1995-01-01',
            date_of_joining='2024-01-01',
            gender='M',
            employment_type='full_time',
            department=self.dept_sales,
            designation=self.desig,
            work_state='Karnataka',
        )
        self.assertIsNone(emp_no_login.user)

        # Updating employee with personal_email auto-provisions portal login
        self.client.force_authenticate(user=self.manager1)
        patch_url = f'/api/hr/employees/{emp_no_login.id}/'
        res_patch = self.client.patch(patch_url, {'personal_email': 'autoprovision@test.com'}, format='json')
        self.assertEqual(res_patch.status_code, status.HTTP_200_OK)
        emp_no_login.refresh_from_db()
        self.assertIsNotNone(emp_no_login.user)
        self.assertEqual(emp_no_login.user.email, 'autoprovision@test.com')

        # Employee role cannot reset another employee's password
        reset_url = f'/api/hr/employees/{emp_no_login.id}/reset-portal-password/'
        self.client.force_authenticate(user=self.emp_user1)
        res_forbidden = self.client.post(reset_url, {}, format='json')
        self.assertEqual(res_forbidden.status_code, status.HTTP_403_FORBIDDEN)

        # Manager resets portal password and returns temporary_password
        self.client.force_authenticate(user=self.manager1)
        res_reset = self.client.post(reset_url, {}, format='json')
        self.assertEqual(res_reset.status_code, status.HTTP_200_OK)
        temp_pw = res_reset.data['temporary_password']
        self.assertTrue(len(temp_pw) >= 8)
        emp_no_login.user.refresh_from_db()
        self.assertTrue(emp_no_login.user.check_password(temp_pw))
