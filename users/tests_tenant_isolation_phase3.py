import datetime
from rest_framework import status
from rest_framework.test import APITestCase

from billing.models import Customer, SalesInvoice, Vendor
from billing.returns_views import CreditNoteSerializer, DebitNoteSerializer
from billing.serializers import PaymentSerializer, SalesInvoiceSerializer
from billing.serializers_purchase_order import PurchaseOrderSerializer
from billing.serializers_sidecar import DeliveryChallanSerializer, QuotationSerializer
from hr.models import Department, Designation, Employee, LeaveType
from hr.serializers import AttendanceRecordSerializer, EmployeeSerializer, LeaveApplicationSerializer
from inventory.models import Product, ProductBatch, Warehouse
from inventory.serializers import PriceListSerializer, SchemeSerializer, StockTransferSerializer
from inventory.serializers_sidecar import BillOfMaterialSerializer, StockJournalSerializer
from lead_ops.models import EmployeeGroup, LeadCampaign
from lead_ops.serializers import EmployeeGroupSerializer, LeadCampaignSerializer, LeadSerializer
from ledger.models import Account, AccountType
from ledger.serializers import AccountSerializer, GeneralLedgerEntrySerializer
from users.models import User


class TenantIsolationPhase3FKTests(APITestCase):
    def setUp(self):
        self.tenant_a = User.objects.create_user(
            username='p3_a@example.com', email='p3_a@example.com', password='Password123!',
            business_name='Alpha P3', role='admin', is_lifetime_free=True,
        )
        self.tenant_b = User.objects.create_user(
            username='p3_b@example.com', email='p3_b@example.com', password='Password123!',
            business_name='Beta P3', role='admin', is_lifetime_free=True,
        )
        self.req_a = type('Req', (), {'user': self.tenant_a})()

        # Tenant B fixtures (foreign)
        self.cust_b = Customer.objects.create(created_by=self.tenant_b, name='Secret Beta Customer')
        self.vend_b = Vendor.objects.create(created_by=self.tenant_b, name='Secret Beta Vendor')
        self.wh_b = Warehouse.objects.create(created_by=self.tenant_b, name='Secret Beta WH', code='WHB')
        self.prod_b = Product.objects.create(created_by=self.tenant_b, name='Secret Beta Prod', price=10, sale_price=12)
        self.batch_b = ProductBatch.objects.create(product=self.prod_b, batch_number='BATCH-B1', cost_price=10)
        self.inv_b = SalesInvoice.objects.create(
            created_by=self.tenant_b, invoice_number='INV-B99',
            invoice_date=datetime.date(2025, 1, 1), customer=self.cust_b, customer_name=self.cust_b.name, total_amount=100,
        )
        self.acct_b = Account.objects.create(
            created_by=self.tenant_b, code='9001', name='Secret Beta Account', account_type=AccountType.ASSET,
        )
        self.dept_b = Department.objects.create(tenant=self.tenant_b, name='Secret Beta Dept')
        self.desig_b = Designation.objects.create(tenant=self.tenant_b, name='Secret Beta Desig')
        self.emp_user_b = User.objects.create_user(
            username=f"{self.tenant_b.id}:secret@beta.com", email='secret@beta.com',
            password='Password123!', role='employee', parent=self.tenant_b,
        )
        self.emp_b = Employee.objects.create(
            tenant=self.tenant_b, full_name='Secret Beta Employee',
            date_of_birth=datetime.date(1995, 1, 1), date_of_joining=datetime.date(2024, 1, 1),
            gender='M', employment_type='full_time', department=self.dept_b,
            designation=self.desig_b, work_state='Karnataka', user=self.emp_user_b,
        )
        self.lt_b = LeaveType.objects.create(tenant=self.tenant_b, name='Secret Leave', annual_entitlement=5)
        self.grp_b = EmployeeGroup.objects.create(
            tenant=self.tenant_b, department=self.dept_b, name='Secret Group', manager=self.tenant_b,
        )
        self.camp_b = LeadCampaign.objects.create(tenant=self.tenant_b, group=self.grp_b, name='Secret Camp')

        # Tenant A fixtures (own)
        self.wh_a = Warehouse.objects.create(created_by=self.tenant_a, name='Alpha WH', code='WHA')
        self.dept_a = Department.objects.create(tenant=self.tenant_a, name='Alpha Dept')

    def _assert_rejected_no_pii(self, serializer_cls, data, bad_field, secret_text=None):
        s = serializer_cls(data=data, context={'request': self.req_a})
        self.assertFalse(s.is_valid(), f"{serializer_cls.__name__} unexpectedly accepted foreign {bad_field}")
        if secret_text:
            self.assertNotIn(secret_text, str(s.errors))

    def test_billing_foreign_fk_rejected(self):
        self._assert_rejected_no_pii(
            PaymentSerializer,
            {'customer': str(self.cust_b.id), 'date': '2025-01-01', 'amount': '50.00', 'mode': 'cash'},
            'customer', self.cust_b.name,
        )
        self._assert_rejected_no_pii(
            PaymentSerializer,
            {'invoice': str(self.inv_b.id), 'date': '2025-01-01', 'amount': '50.00', 'mode': 'cash'},
            'invoice',
        )
        self._assert_rejected_no_pii(
            PurchaseOrderSerializer,
            {'vendor_id': str(self.vend_b.id), 'items': []},
            'vendor_id', self.vend_b.name,
        )
        self._assert_rejected_no_pii(
            SalesInvoiceSerializer,
            {'warehouse': str(self.wh_b.id), 'invoice_date': '2025-01-01', 'items': []},
            'warehouse',
        )
        self._assert_rejected_no_pii(
            DeliveryChallanSerializer,
            {'customer': str(self.cust_b.id), 'warehouse': str(self.wh_a.id), 'items': []},
            'customer',
        )
        self._assert_rejected_no_pii(
            QuotationSerializer,
            {'customer': str(self.cust_b.id), 'items': []},
            'customer',
        )
        self._assert_rejected_no_pii(
            CreditNoteSerializer,
            {'warehouse': str(self.wh_b.id), 'reason': 'return', 'without_gst': True, 'items': []},
            'warehouse',
        )
        self._assert_rejected_no_pii(
            DebitNoteSerializer,
            {'warehouse': str(self.wh_b.id), 'reason': 'return', 'without_gst': True, 'items': []},
            'warehouse',
        )

    def test_inventory_foreign_fk_rejected(self):
        self._assert_rejected_no_pii(
            PriceListSerializer,
            {'name': 'PL A', 'items': [{'product': str(self.prod_b.id), 'price': '10.00', 'min_qty': 1}]},
            'product',
        )
        self._assert_rejected_no_pii(
            SchemeSerializer,
            {'name': 'Sch A', 'scheme_type': 'discount', 'product': str(self.prod_b.id), 'start_date': '2025-01-01', 'end_date': '2025-12-31'},
            'product',
        )
        self._assert_rejected_no_pii(
            BillOfMaterialSerializer,
            {'name': 'BOM A', 'finished_good': str(self.prod_b.id)},
            'finished_good',
        )
        self._assert_rejected_no_pii(
            StockJournalSerializer,
            {'warehouse': str(self.wh_b.id), 'date': '2025-01-01', 'adjustment_type': 'add', 'items': []},
            'warehouse',
        )
        self._assert_rejected_no_pii(
            StockTransferSerializer,
            {'source_warehouse': str(self.wh_b.id), 'destination_warehouse': str(self.wh_a.id), 'items': []},
            'source_warehouse',
        )

    def test_ledger_foreign_fk_rejected(self):
        self._assert_rejected_no_pii(
            AccountSerializer,
            {'code': '1111', 'name': 'Sub Acct', 'account_type': 'asset', 'parent_account': str(self.acct_b.id)},
            'parent_account',
        )
        self._assert_rejected_no_pii(
            GeneralLedgerEntrySerializer,
            {'date': '2025-01-01', 'account': str(self.acct_b.id), 'debit': '10.00', 'credit': '0.00', 'description': 'x'},
            'account',
        )

    def test_hr_foreign_fk_rejected(self):
        self._assert_rejected_no_pii(
            EmployeeSerializer,
            {
                'full_name': 'New Emp', 'date_of_birth': '1995-01-01', 'date_of_joining': '2024-01-01',
                'gender': 'M', 'employment_type': 'full_time',
                'department': str(self.dept_b.id), 'designation': str(self.desig_b.id),
                'branch': str(self.wh_b.id), 'work_state': 'Karnataka',
                'bank_name': 'HDFC', 'bank_account_number': '123456', 'bank_ifsc': 'HDFC0001234', 'account_holder_name': 'New Emp',
            },
            'department',
        )
        self._assert_rejected_no_pii(
            AttendanceRecordSerializer,
            {'employee': str(self.emp_b.id), 'date': '2025-01-01', 'status': 'present'},
            'employee',
        )
        self._assert_rejected_no_pii(
            LeaveApplicationSerializer,
            {'employee': str(self.emp_b.id), 'leave_type': str(self.lt_b.id), 'start_date': '2025-01-02', 'end_date': '2025-01-03', 'reason': 'x'},
            'employee',
        )

    def test_lead_ops_foreign_fk_rejected_without_pii_leak(self):
        self._assert_rejected_no_pii(
            EmployeeGroupSerializer,
            {'department': str(self.dept_a.id), 'name': 'Grp A', 'member_ids': [str(self.emp_b.id)]},
            'member_ids', self.emp_b.full_name,
        )
        self._assert_rejected_no_pii(
            EmployeeGroupSerializer,
            {'department': str(self.dept_b.id), 'name': 'Grp A'},
            'department',
        )
        self._assert_rejected_no_pii(
            LeadCampaignSerializer,
            {'group': str(self.grp_b.id), 'name': 'Camp A'},
            'group',
        )
        self._assert_rejected_no_pii(
            LeadSerializer,
            {'campaign': str(self.camp_b.id), 'name': 'Lead A', 'assigned_caller': str(self.emp_b.id)},
            'campaign',
        )
