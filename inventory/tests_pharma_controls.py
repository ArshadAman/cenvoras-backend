from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIRequestFactory

from billing.models import Customer, Vendor
from billing.serializers import PurchaseBillSerializer, SalesInvoiceSerializer
from inventory.models import Product, ProductBatch, StockPoint, Warehouse
from inventory.serializers import StockTransferSerializer, WarehouseSerializer

User = get_user_model()


class PharmaMultiWarehouseControlsTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.tenant = User.objects.create_user(
            username='kaira_admin',
            email='admin@kairadrugs.test',
            password='Password123!',
            role='admin',
            business_name='Kaira Drugs',
            business_address='Plot 12, Pharma Park',
            gstin='27AABCU9603R1ZM',
            state='Maharashtra',
        )
        self.wh_store_a = Warehouse.objects.create(
            created_by=self.tenant,
            name='Store A',
            code='STRA',
            warehouse_type='store',
            state='Maharashtra',
            dl_number_20b='MH-20B-001',
            dl_number_21b='MH-21B-001',
            dl_expiry_date=date.today() + timedelta(days=365),
        )
        self.wh_store_b = Warehouse.objects.create(
            created_by=self.tenant,
            name='Store B',
            code='STRB',
            warehouse_type='store',
            state='Maharashtra',
        )
        self.staff_a = User.objects.create_user(
            username=f'{self.tenant.id}:cashier_a@kairadrugs.test',
            email='cashier_a@kairadrugs.test',
            password='Password123!',
            role='salesman',
            parent=self.tenant,
            permissions={'sales': 'edit', 'allowed_warehouses': [str(self.wh_store_a.id)]},
        )
        self.customer = Customer.objects.create(
            created_by=self.tenant,
            name='Walk-in Customer',
            state='Maharashtra',
        )
        self.vendor = Vendor.objects.create(
            created_by=self.tenant,
            name='Apex API Suppliers',
            state='Maharashtra',
        )
        self.product = Product.objects.create(
            created_by=self.tenant,
            name='Amoxicillin 500mg',
            hsn_sac_code='3004',
            price=Decimal('50.00'),
            sale_price=Decimal('100.00'),
            tax=Decimal('12.00'),
        )
        self.quarantine_batch = ProductBatch.objects.create(
            product=self.product,
            batch_number='B-QUAR',
            expiry_date=date.today() + timedelta(days=30),
            quality_status='quarantine',
            sale_price=Decimal('100.00'),
        )
        self.expired_batch = ProductBatch.objects.create(
            product=self.product,
            batch_number='B-EXP',
            expiry_date=date.today() - timedelta(days=5),
            quality_status='released',
            sale_price=Decimal('100.00'),
        )
        self.valid_batch = ProductBatch.objects.create(
            product=self.product,
            batch_number='B-GOOD',
            expiry_date=date.today() + timedelta(days=180),
            quality_status='released',
            sale_price=Decimal('100.00'),
        )
        for batch in (self.quarantine_batch, self.expired_batch, self.valid_batch):
            StockPoint.objects.create(warehouse=self.wh_store_a, batch=batch, quantity=Decimal('50.000'))

    def _req(self, user):
        req = self.factory.post('/')
        req.user = user
        return req

    def test_warehouse_serializer_exposes_drug_licenses(self):
        data = WarehouseSerializer(self.wh_store_a).data
        self.assertEqual(data['dl_number_20b'], 'MH-20B-001')
        self.assertEqual(data['dl_number_21b'], 'MH-21B-001')
        self.assertIsNotNone(data['dl_expiry_date'])

    def test_sales_invoice_blocks_quarantine_and_expired_batches(self):
        base_payload = {
            'customer': str(self.customer.id),
            'customer_name': self.customer.name,
            'warehouse': str(self.wh_store_a.id),
            'invoice_date': date.today().isoformat(),
            'status': 'final',
        }
        quar_payload = {
            **base_payload,
            'items': [{
                'product': str(self.product.id),
                'batch': str(self.quarantine_batch.id),
                'quantity': '1',
                'price': '100',
                'tax': '12',
            }],
        }
        ser_q = SalesInvoiceSerializer(data=quar_payload, context={'request': self._req(self.tenant)})
        self.assertFalse(ser_q.is_valid())
        self.assertIn('quarantine', str(ser_q.errors).lower())

        exp_payload = {
            **base_payload,
            'items': [{
                'product': str(self.product.id),
                'batch': str(self.expired_batch.id),
                'quantity': '1',
                'price': '100',
                'tax': '12',
            }],
        }
        ser_e = SalesInvoiceSerializer(data=exp_payload, context={'request': self._req(self.tenant)})
        self.assertFalse(ser_e.is_valid())
        self.assertIn('expired', str(ser_e.errors).lower())

        override_payload = {**exp_payload, 'allow_expired_batch': True}
        ser_override = SalesInvoiceSerializer(data=override_payload, context={'request': self._req(self.tenant)})
        self.assertTrue(ser_override.is_valid(), ser_override.errors)

    def test_fefo_skips_quarantine_and_expired_batches(self):
        payload = {
            'customer': str(self.customer.id),
            'customer_name': self.customer.name,
            'warehouse': str(self.wh_store_a.id),
            'invoice_date': date.today().isoformat(),
            'status': 'final',
            'items': [{
                'product': str(self.product.id),
                'quantity': '2',
                'price': '100',
                'tax': '12',
            }],
        }
        ser = SalesInvoiceSerializer(data=payload, context={'request': self._req(self.tenant)})
        self.assertTrue(ser.is_valid(), ser.errors)
        self.assertEqual(ser.validated_data['items'][0]['batch'].id, self.valid_batch.id)

    def test_store_rbac_restricts_billing_purchase_and_outgoing_transfer(self):
        # Store A staff cannot bill from Store B
        inv_payload = {
            'customer': str(self.customer.id),
            'customer_name': self.customer.name,
            'warehouse': str(self.wh_store_b.id),
            'invoice_date': date.today().isoformat(),
            'status': 'final',
            'items': [{
                'product': str(self.product.id),
                'batch': str(self.valid_batch.id),
                'quantity': '1',
                'price': '100',
                'tax': '12',
            }],
        }
        ser_inv = SalesInvoiceSerializer(data=inv_payload, context={'request': self._req(self.staff_a)})
        self.assertFalse(ser_inv.is_valid())
        self.assertIn('warehouse', ser_inv.errors)

        # Store A staff CAN bill from Store A
        inv_payload['warehouse'] = str(self.wh_store_a.id)
        ser_inv_ok = SalesInvoiceSerializer(data=inv_payload, context={'request': self._req(self.staff_a)})
        self.assertTrue(ser_inv_ok.is_valid(), ser_inv_ok.errors)

        # Store A staff cannot receive purchase into Store B
        po_payload = {
            'vendor': str(self.vendor.id),
            'vendor_name': self.vendor.name,
            'bill_number': 'PB-1001',
            'bill_date': date.today().isoformat(),
            'total_amount': '280.00',
            'warehouse': str(self.wh_store_b.id),
            'items': [{
                'product': str(self.product.id),
                'quantity': '5',
                'price': '50',
                'tax': '12',
                'amount': '280.00',
            }],
        }
        ser_po = PurchaseBillSerializer(data=po_payload, context={'request': self._req(self.staff_a)})
        self.assertFalse(ser_po.is_valid())
        self.assertIn('warehouse', ser_po.errors)

        # Store A staff cannot transfer OUT from Store B
        tr_payload = {
            'source_warehouse': str(self.wh_store_b.id),
            'destination_warehouse': str(self.wh_store_a.id),
            'items': [{
                'product': str(self.product.id),
                'batch': str(self.valid_batch.id),
                'quantity': '1',
            }],
        }
        ser_tr = StockTransferSerializer(data=tr_payload, context={'request': self._req(self.staff_a)})
        self.assertFalse(ser_tr.is_valid())
        self.assertIn('source_warehouse', ser_tr.errors)
