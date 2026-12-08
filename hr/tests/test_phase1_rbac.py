import datetime
from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from hr.models import (
    Department,
    Designation,
    Employee,
    EmployeeAdvanceLoan,
    EmployeeNotification,
    LeaveType,
    OvertimeRecord,
)
from users.models import User


class HRPhase1RBACTests(APITestCase):
    def setUp(self):
        self.email_patcher1 = patch('hr.tasks.send_employee_account_creation_email.delay')
        self.email_patcher2 = patch('hr.tasks.send_employee_account_creation_email')
        self.email_patcher1.start()
        self.email_patcher2.start()

        self.tenant_a = User.objects.create_user(
            username='hr_owner_a@example.com',
            email='hr_owner_a@example.com',
            password='Password123!',
            business_name='Alpha HR',
            role='admin',
        )
        self.tenant_b = User.objects.create_user(
            username='hr_owner_b@example.com',
            email='hr_owner_b@example.com',
            password='Password123!',
            business_name='Beta HR',
            role='admin',
        )
        self.manager_a = User.objects.create_user(
            username=f"{self.tenant_a.id}:mgr@alpha.com",
            email='mgr@alpha.com',
            password='Password123!',
            role='manager',
            parent=self.tenant_a,
        )
        self.emp_user_a1 = User.objects.create_user(
            username=f"{self.tenant_a.id}:emp1@alpha.com",
            email='emp1@alpha.com',
            password='Password123!',
            role='employee',
            parent=self.tenant_a,
        )
        self.emp_user_a2 = User.objects.create_user(
            username=f"{self.tenant_a.id}:emp2@alpha.com",
            email='emp2@alpha.com',
            password='Password123!',
            role='employee',
            parent=self.tenant_a,
        )

        self.dept_a = Department.objects.create(tenant=self.tenant_a, name='Eng A')
        self.desig_a = Designation.objects.create(tenant=self.tenant_a, name='Dev A')
        self.dept_b = Department.objects.create(tenant=self.tenant_b, name='Eng B')
        self.desig_b = Designation.objects.create(tenant=self.tenant_b, name='Dev B')

        self.emp_a1 = Employee.objects.create(
            tenant=self.tenant_a,
            full_name='Emp One',
            date_of_birth=datetime.date(1995, 1, 1),
            date_of_joining=datetime.date(2024, 1, 1),
            gender='M',
            employment_type='full_time',
            department=self.dept_a,
            designation=self.desig_a,
            work_state='Karnataka',
            personal_email='emp1@alpha.com',
            user=self.emp_user_a1,
        )
        self.emp_a2 = Employee.objects.create(
            tenant=self.tenant_a,
            full_name='Emp Two',
            date_of_birth=datetime.date(1995, 1, 1),
            date_of_joining=datetime.date(2024, 1, 1),
            gender='F',
            employment_type='full_time',
            department=self.dept_a,
            designation=self.desig_a,
            work_state='Karnataka',
            personal_email='emp2@alpha.com',
            user=self.emp_user_a2,
        )

    def tearDown(self):
        self.email_patcher1.stop()
        self.email_patcher2.stop()

    def test_multi_tenant_same_email_employee_provisioning(self):
        shared_email = 'shared.emp@company.com'

        self.client.force_authenticate(user=self.tenant_a)
        res_a = self.client.post(reverse('employee-list'), {
            'full_name': 'Shared Person',
            'date_of_birth': '1995-05-05',
            'date_of_joining': '2024-05-05',
            'gender': 'M',
            'employment_type': 'full_time',
            'department': str(self.dept_a.id),
            'designation': str(self.desig_a.id),
            'work_state': 'Karnataka',
            'personal_email': shared_email,
            'personal_phone': '9999999991',
            'bank_name': 'HDFC Bank',
            'bank_account_number': '123456789012',
            'bank_ifsc': 'HDFC0001234',
            'account_holder_name': 'Shared Person',
        }, format='json')
        self.assertEqual(res_a.status_code, status.HTTP_201_CREATED, res_a.data)

        self.client.force_authenticate(user=self.tenant_b)
        res_b = self.client.post(reverse('employee-list'), {
            'full_name': 'Shared Person',
            'date_of_birth': '1995-05-05',
            'date_of_joining': '2024-05-05',
            'gender': 'M',
            'employment_type': 'full_time',
            'department': str(self.dept_b.id),
            'designation': str(self.desig_b.id),
            'work_state': 'Karnataka',
            'personal_email': shared_email,
            'personal_phone': '9999999992',
            'bank_name': 'ICICI Bank',
            'bank_account_number': '987654321098',
            'bank_ifsc': 'ICIC0001234',
            'account_holder_name': 'Shared Person',
        }, format='json')
        self.assertEqual(res_b.status_code, status.HTTP_201_CREATED, res_b.data)

    def test_employee_user_link_and_reset_portal_password_restrictions(self):
        self.client.force_authenticate(user=self.tenant_a)
        # Cannot link Employee to root admin or manager
        res_link_admin = self.client.patch(
            reverse('employee-detail', args=[self.emp_a1.id]),
            {'user': str(self.tenant_a.id)},
            format='json',
        )
        self.assertEqual(res_link_admin.status_code, status.HTTP_400_BAD_REQUEST)

        # If an employee somehow has a non-employee user, reset_portal_password blocks it
        self.emp_a2.user = self.manager_a
        self.emp_a2.save(update_fields=['user'])
        res_reset = self.client.post(
            reverse('employee-reset-portal-password', args=[self.emp_a2.id]),
            {},
            format='json',
        )
        self.assertEqual(res_reset.status_code, status.HTTP_403_FORBIDDEN)

    def test_employee_role_lockdowns_and_manager_payroll_blocks(self):
        ot = OvertimeRecord.objects.create(
            tenant=self.tenant_a,
            employee=self.emp_a1,
            date=datetime.date(2025, 1, 10),
            hours=Decimal('2.00'),
        )
        loan = EmployeeAdvanceLoan.objects.create(
            tenant=self.tenant_a,
            employee=self.emp_a1,
            record_type='advance',
            original_amount=Decimal('5000.00'),
            outstanding_balance=Decimal('5000.00'),
            monthly_installment=Decimal('1000.00'),
            disbursement_date=datetime.date(2025, 1, 10),
        )
        broadcast = EmployeeNotification.objects.create(
            tenant=self.tenant_a,
            title='Company Holiday',
            message='Closed tomorrow',
            employee=None,
        )
        lt = LeaveType.objects.create(tenant=self.tenant_a, name='Special Leave', annual_entitlement=5)

        self.client.force_authenticate(user=self.emp_user_a1)
        self.assertEqual(self.client.post(reverse('employee-list'), {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(reverse('employee-increment-salary', args=[self.emp_a1.id]), {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(reverse('attendance-list'), {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.client.get(reverse('attendance-employee-summary'), {'employee_id': str(self.emp_a2.id)}).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(self.client.post(reverse('leave-type-list'), {'name': 'Hack'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(reverse('leave-type-detail', args=[lt.id]), {'name': 'Hack'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(reverse('overtime-approve', args=[ot.id]), {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(reverse('advance-loan-approve', args=[loan.id]), {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(reverse('advance-loan-close', args=[loan.id]), {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.delete(reverse('notification-detail', args=[broadcast.id])).status_code, status.HTTP_403_FORBIDDEN)

        # Manager blocked from salary/payroll endpoints
        self.client.force_authenticate(user=self.manager_a)
        self.assertEqual(self.client.get(reverse('salary-structure-list')).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(reverse('salary-assignment-list')).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(reverse('salary-history-list')).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(reverse('hrms-settings')).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(reverse('hr-reports')).status_code, status.HTTP_403_FORBIDDEN)

    def test_employee_checkin_checkout_flow(self):
        self.client.force_authenticate(user=self.emp_user_a1)
        res_today = self.client.get(reverse('attendance-today-status'))
        self.assertEqual(res_today.status_code, status.HTTP_200_OK)

        res_in = self.client.post(reverse('attendance-check-in'), {}, format='json')
        self.assertIn(res_in.status_code, (status.HTTP_200_OK, status.HTTP_201_CREATED))
        self.assertIsNotNone(res_in.data.get('check_in_time'))

        res_out = self.client.post(reverse('attendance-check-out'), {}, format='json')
        self.assertEqual(res_out.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(res_out.data.get('check_out_time'))
