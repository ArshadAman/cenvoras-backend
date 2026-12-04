from decimal import Decimal
from django.test import TestCase
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework import status

from inventory.models import Product, Warehouse
from billing.models import Customer, Vendor, SalesInvoice, PurchaseOrder
from billing.models_sidecar import Quotation, QuotationItem, SalesOrder, SalesOrderItem, DeliveryChallan
from billing.sync_service import DocumentSyncService

User = get_user_model()


class ConversionIsolationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='sync_tester', email='sync@test.com', password='password123')
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        self.warehouse = Warehouse.objects.create(name='Main Hub', created_by=self.user)
        self.customer = Customer.objects.create(name='Acme Corp', created_by=self.user)
        self.vendor = Vendor.objects.create(name='Global Supplies', created_by=self.user)

        self.product1 = Product.objects.create(
            name='Industrial Widget',
            price=Decimal('100.00'),
            sale_price=Decimal('150.00'),
            stock=100,
            unit='pcs',
            hsn_sac_code='8481',
            created_by=self.user
        )
        self.product2 = Product.objects.create(
            name='Precision Bolt',
            price=Decimal('10.00'),
            sale_price=Decimal('20.00'),
            stock=500,
            unit='pcs',
            hsn_sac_code='7318',
            created_by=self.user
        )

    def test_full_chain_conversion_and_invoice_edit_isolation(self):
        """
        Tests:
        1. Quotation -> Sales Order -> Delivery Challan -> Sales Invoice
        2. Alter item in Sales Invoice (increase qty + change price)
        3. Verify Delivery Challan, Sales Order, and Quotation content remain completely unchanged.
        """
        quotation = Quotation.objects.create(
            quotation_number='QT-TEST-001',
            customer=self.customer,
            quotation_date='2026-10-04',
            status='approved',
            created_by=self.user
        )
        q_item1 = QuotationItem.objects.create(
            quotation=quotation,
            product=self.product1,
            quantity=10,
            price=Decimal('150.00'),
            amount=Decimal('1500.00'),
            unit='pcs'
        )
        QuotationItem.objects.create(
            quotation=quotation,
            product=self.product2,
            quantity=20,
            price=Decimal('20.00'),
            amount=Decimal('400.00'),
            unit='pcs'
        )
        DocumentSyncService.recalculate_document_total(quotation)
        self.assertEqual(quotation.total_amount, Decimal('1900.00'))

        conv_so_res = self.client.post(f'/api/billing/quotations/{quotation.id}/convert-to-sales-order/')
        self.assertEqual(conv_so_res.status_code, status.HTTP_200_OK)
        sales_order = SalesOrder.objects.get(id=conv_so_res.data['sales_order_id'])
        so_item1 = sales_order.items.get(product=self.product1)

        conv_dc_res = self.client.post(f'/api/billing/sales-orders/{sales_order.id}/convert_to_challan/')
        self.assertEqual(conv_dc_res.status_code, status.HTTP_201_CREATED)
        challan = DeliveryChallan.objects.get(id=conv_dc_res.data['challan_id'])
        dc_item1 = challan.items.get(product=self.product1)

        conv_inv_res = self.client.post(f'/api/billing/delivery-challans/{challan.id}/convert_to_invoice/')
        self.assertEqual(conv_inv_res.status_code, status.HTTP_200_OK)
        invoice = SalesInvoice.objects.get(id=conv_inv_res.data['invoice_id'])
        inv_items = list(invoice.items.all())
        inv_item1 = next(item for item in inv_items if item.product_id == self.product1.id)
        inv_item2 = next(item for item in inv_items if item.product_id == self.product2.id)

        # Edit Sales Invoice: increase quantity of product1 from 10 to 14 and change price to 175
        patch_payload = {
            'items': [
                {
                    'id': str(inv_item1.id),
                    'source_item_id': str(inv_item1.source_item_id),
                    'product': str(self.product1.id),
                    'quantity': 14,
                    'price': '175.00',
                    'unit': 'pcs',
                    'hsn_sac_code': '8481',
                },
                {
                    'id': str(inv_item2.id),
                    'source_item_id': str(inv_item2.source_item_id),
                    'product': str(self.product2.id),
                    'quantity': 20,
                    'price': '20.00',
                    'unit': 'pcs',
                    'hsn_sac_code': '7318',
                }
            ]
        }
        res_edit = self.client.patch(f'/api/billing/sales-invoices/{invoice.id}/edit/', patch_payload, format='json')
        self.assertEqual(res_edit.status_code, status.HTTP_200_OK, res_edit.data)

        # Invoice updated: 14 * 175 + 20 * 20 = 2450 + 400 = 2850.00
        invoice.refresh_from_db()
        self.assertEqual(invoice.total_amount, Decimal('2850.00'))

        # Delivery Challan remains completely untouched!
        challan.refresh_from_db()
        dc_item1.refresh_from_db()
        self.assertEqual(dc_item1.quantity, 10)
        self.assertEqual(dc_item1.price, Decimal('150.00'))
        self.assertEqual(challan.total_amount, Decimal('1900.00'))

        # Sales Order remains untouched
        sales_order.refresh_from_db()
        so_item1.refresh_from_db()
        self.assertEqual(so_item1.quantity, 10)
        self.assertEqual(so_item1.dispatched_quantity, 10)
        self.assertEqual(sales_order.total_amount, Decimal('1900.00'))

        # Quotation remains untouched
        quotation.refresh_from_db()
        q_item1.refresh_from_db()
        self.assertEqual(q_item1.quantity, 10)
        self.assertEqual(quotation.total_amount, Decimal('1900.00'))

    def test_invoice_item_deletion_and_addition_do_not_mutate_challan(self):
        """
        Deleting a line item and adding a new line item in Sales Invoice (with confirmation
        when reducing below challan qty) must NOT alter Delivery Challan, Sales Order, or Quotation.
        """
        quotation = Quotation.objects.create(
            quotation_number='QT-TEST-002',
            customer=self.customer,
            quotation_date='2026-10-04',
            status='approved',
            created_by=self.user
        )
        QuotationItem.objects.create(
            quotation=quotation, product=self.product1, quantity=5, price=Decimal('100.00'), amount=Decimal('500.00')
        )
        QuotationItem.objects.create(
            quotation=quotation, product=self.product2, quantity=10, price=Decimal('10.00'), amount=Decimal('100.00')
        )
        DocumentSyncService.recalculate_document_total(quotation)

        res_so = self.client.post(f'/api/billing/quotations/{quotation.id}/convert-to-sales-order/')
        so = SalesOrder.objects.get(id=res_so.data['sales_order_id'])

        res_dc = self.client.post(f'/api/billing/sales-orders/{so.id}/convert_to_challan/')
        dc = DeliveryChallan.objects.get(id=res_dc.data['challan_id'])

        res_inv = self.client.post(f'/api/billing/delivery-challans/{dc.id}/convert_to_invoice/')
        inv = SalesInvoice.objects.get(id=res_inv.data['invoice_id'])
        inv_item1 = inv.items.filter(product=self.product1).first()

        product3 = Product.objects.create(
            name='Extra Bolt', price=Decimal('5.00'), sale_price=Decimal('8.00'), stock=100, hsn_sac_code='7318', created_by=self.user
        )

        # Edit Invoice: Delete product2 line, keep product1 line, add product3 line (confirmed)
        patch_payload = {
            'confirm_challan_stock_adjustment': True,
            'items': [
                {
                    'id': str(inv_item1.id),
                    'source_item_id': str(inv_item1.source_item_id),
                    'product': str(self.product1.id),
                    'quantity': 5,
                    'price': '100.00',
                    'unit': 'pcs',
                    'hsn_sac_code': '8481',
                },
                {
                    'product': str(product3.id),
                    'quantity': 2,
                    'price': '8.00',
                    'unit': 'pcs',
                    'hsn_sac_code': '7318',
                }
            ]
        }
        res_edit = self.client.patch(f'/api/billing/sales-invoices/{inv.id}/edit/', patch_payload, format='json')
        self.assertEqual(res_edit.status_code, status.HTTP_200_OK, res_edit.data)

        # Invoice has product1 and product3
        inv.refresh_from_db()
        self.assertEqual(inv.items.count(), 2)
        self.assertEqual(inv.total_amount, Decimal('516.00'))

        # Delivery Challan STILL has product1 and product2, NOT product3!
        dc.refresh_from_db()
        self.assertEqual(dc.items.count(), 2)
        self.assertTrue(dc.items.filter(product=self.product2).exists())
        self.assertFalse(dc.items.filter(product=product3).exists())
        self.assertEqual(dc.total_amount, Decimal('600.00'))

        # Sales Order and Quotation remain untouched
        so.refresh_from_db()
        self.assertTrue(so.items.filter(product=self.product1).exists())
        self.assertTrue(so.items.filter(product=self.product2).exists())
        self.assertFalse(so.items.filter(product=product3).exists())

        quotation.refresh_from_db()
        self.assertEqual(quotation.items.count(), 2)
        self.assertEqual(quotation.total_amount, Decimal('600.00'))

    def test_source_quotation_edit_does_not_overwrite_converted_sales_order(self):
        """
        Editing a Quotation after conversion must NOT overwrite the already-created Sales Order.
        """
        quotation = Quotation.objects.create(
            quotation_number='QT-TEST-003',
            customer=self.customer,
            quotation_date='2026-10-04',
            status='approved',
            created_by=self.user
        )
        q_item = QuotationItem.objects.create(
            quotation=quotation, product=self.product1, quantity=10, price=Decimal('150.00'), amount=Decimal('1500.00')
        )
        DocumentSyncService.recalculate_document_total(quotation)

        res_so = self.client.post(f'/api/billing/quotations/{quotation.id}/convert-to-sales-order/')
        so = SalesOrder.objects.get(id=res_so.data['sales_order_id'])

        patch_payload = {
            'items': [
                {
                    'id': q_item.id,
                    'product': self.product1.id,
                    'quantity': 12,
                    'price': '180.00',
                    'unit': 'pcs',
                }
            ]
        }
        res_q_edit = self.client.patch(f'/api/billing/quotations/{quotation.id}/', patch_payload, format='json')
        self.assertEqual(res_q_edit.status_code, status.HTTP_200_OK, res_q_edit.data)
        quotation.refresh_from_db()
        self.assertEqual(quotation.total_amount, Decimal('2160.00'))

        # Converted Sales Order remains completely untouched
        so.refresh_from_db()
        so_item = so.items.first()
        self.assertEqual(so_item.quantity, 10)
        self.assertEqual(so_item.price, Decimal('150.00'))
        self.assertEqual(so.total_amount, Decimal('1500.00'))

    def test_sales_order_and_purchase_order_edits_are_isolated(self):
        """
        Editing a PurchaseOrder converted from SalesOrder (or editing the SalesOrder)
        must NOT mutate the other document.
        """
        order = SalesOrder.objects.create(
            order_number='SO-TEST-PO',
            customer=self.customer,
            date='2026-10-04',
            total_amount=Decimal('300.00'),
            created_by=self.user
        )
        so_item = SalesOrderItem.objects.create(
            order=order, product=self.product1, quantity=2, price=Decimal('150.00'), amount=Decimal('300.00')
        )

        res_po = self.client.post(f'/api/billing/sales-orders/{order.id}/convert_to_purchase_order/', {
            'vendor_id': str(self.vendor.id),
        })
        self.assertEqual(res_po.status_code, status.HTTP_201_CREATED, res_po.data)
        po = PurchaseOrder.objects.get(id=res_po.data['purchase_order_id'])
        po_item = po.items.first()

        # Edit PO quantity to 9
        res_po_edit = self.client.patch(f'/api/billing/purchase-orders/{po.id}/', {
            'items': [
                {
                    'id': str(po_item.id),
                    'product': str(self.product1.id),
                    'quantity': 9,
                    'price': '100.00',
                    'unit': 'pcs',
                }
            ]
        }, format='json')
        self.assertEqual(res_po_edit.status_code, status.HTTP_200_OK, res_po_edit.data)

        order.refresh_from_db()
        so_item.refresh_from_db()
        self.assertEqual(so_item.quantity, 2)
        self.assertEqual(order.total_amount, Decimal('300.00'))

        # Edit SalesOrder quantity to 5 -> PO remains 9
        res_so_edit = self.client.patch(f'/api/billing/sales-orders/{order.id}/', {
            'items': [
                {
                    'id': so_item.id,
                    'product': self.product1.id,
                    'quantity': 5,
                    'price': '150.00',
                    'unit': 'pcs',
                }
            ]
        }, format='json')
        self.assertEqual(res_so_edit.status_code, status.HTTP_200_OK, res_so_edit.data)

        po.refresh_from_db()
        po_item.refresh_from_db()
        self.assertEqual(po_item.quantity, 9)
        self.assertEqual(po.total_amount, Decimal('900.00'))
