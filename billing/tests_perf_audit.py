from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from billing.models import Customer, PurchaseBill, PurchaseOrder, SalesInvoice, SalesInvoiceItem, Vendor
from inventory.models import Product

User = get_user_model()


class ErpPerformanceAuditTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.tenant = User.objects.create_user(
            username="perf_tenant",
            email="perf@cenvora.test",
            password="testpassword123",
            first_name="Perf",
            last_name="Tenant",
            is_lifetime_free=True,
        )
        self.customer = Customer.objects.create(
            created_by=self.tenant,
            name="Acme Corp",
            email="acme@example.com",
            state="Maharashtra",
        )
        self.vendor = Vendor.objects.create(
            created_by=self.tenant,
            name="Supply Co",
        )
        self.product = Product.objects.create(
            created_by=self.tenant,
            name="Widget Pro",
            price=Decimal("100.00"),
            stock=Decimal("500.000"),
            hsn_sac_code="8471",
        )
        token = RefreshToken.for_user(self.tenant)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.access_token}")

    def _create_invoices(self, count: int):
        for idx in range(1, count + 1):
            inv = SalesInvoice.objects.create(
                created_by=self.tenant,
                customer=self.customer,
                customer_name=self.customer.name,
                invoice_number=f"INV-{idx:04d}",
                invoice_date=date(2026, 1, 1),
                status="final",
                total_amount=Decimal("200.00"),
            )
            SalesInvoiceItem.objects.create(
                sales_invoice=inv,
                product=self.product,
                quantity=Decimal("2.000"),
                price=Decimal("100.00"),
                discount=Decimal("0.00"),
                tax=Decimal("0.00"),
                amount=Decimal("200.00"),
                row_type="item",
                sort_order=0,
            )

    def test_sales_invoice_list_paginated_and_bounded_queries(self):
        self._create_invoices(25)

        # Warm up middleware cache if applicable
        res = self.client.get("/api/billing/sales-invoices/?page=1&page_size=15")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["count"], 25)
        self.assertEqual(res.data["total_pages"], 2)
        self.assertEqual(res.data["current_page"], 1)
        self.assertEqual(len(res.data["results"]), 15)

        row = res.data["results"][0]
        self.assertEqual(row["item_count"], 1)
        self.assertEqual(Decimal(str(row["untaxed_amount"])), Decimal("200.00"))
        self.assertNotIn("items", row)

        with CaptureQueriesContext(connection) as ctx:
            res2 = self.client.get("/api/billing/sales-invoices/?page=2&page_size=15")
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res2.data["results"]), 10)
        # O(1) bounded queries: auth + count + page query (<= 8 queries)
        self.assertLessEqual(len(ctx), 8, f"Expected <= 8 queries, got {len(ctx)}")

    def test_sales_invoice_search_no_duplicates(self):
        inv = SalesInvoice.objects.create(
            created_by=self.tenant,
            customer=self.customer,
            customer_name=self.customer.name,
            invoice_number="INV-SEARCH-1",
            invoice_date=date(2026, 1, 1),
            status="final",
            total_amount=Decimal("200.00"),
        )
        SalesInvoiceItem.objects.create(
            sales_invoice=inv,
            product=self.product,
            description="Widget special line 1",
            quantity=Decimal("1.000"),
            price=Decimal("100.00"),
            amount=Decimal("100.00"),
        )
        SalesInvoiceItem.objects.create(
            sales_invoice=inv,
            product=self.product,
            description="Widget special line 2",
            quantity=Decimal("1.000"),
            price=Decimal("100.00"),
            amount=Decimal("100.00"),
        )

        res = self.client.get("/api/billing/sales-invoices/?search=Widget")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(len(res.data["results"]), 1)

    def test_purchase_bill_and_order_lists_paginated(self):
        for idx in range(1, 18):
            PurchaseBill.objects.create(
                created_by=self.tenant,
                vendor=self.vendor,
                vendor_name=self.vendor.name,
                bill_number=f"PB-{idx:03d}",
                bill_date=date(2026, 1, 1),
                total_amount=Decimal("100.00"),
            )
            PurchaseOrder.objects.create(
                created_by=self.tenant,
                vendor=self.vendor,
                po_number=f"PO-{idx:03d}",
                expected_date=date(2026, 1, 1),
                total_amount=Decimal("100.00"),
            )

        pb_res = self.client.get("/api/billing/purchase-bills/?page=1&limit=10")
        self.assertEqual(pb_res.status_code, status.HTTP_200_OK)
        self.assertEqual(pb_res.data["count"], 17)
        self.assertEqual(len(pb_res.data["results"]), 10)

        po_res = self.client.get("/api/billing/purchase-orders/?page=2&page_size=10")
        self.assertEqual(po_res.status_code, status.HTTP_200_OK)
        self.assertEqual(po_res.data["count"], 17)
        self.assertEqual(len(po_res.data["results"]), 7)

    def test_sales_invoice_pdf_reportlab_and_cache(self):
        from unittest.mock import patch
        from billing import invoice_pdf_service

        self._create_invoices(1)
        inv = SalesInvoice.objects.filter(created_by=self.tenant).first()

        with patch(
            "billing.invoice_pdf_service.generate_invoice_pdf",
            wraps=invoice_pdf_service.generate_invoice_pdf,
        ) as spy_render:
            res1 = self.client.post(
                f"/api/billing/sales-invoices/{inv.id}/pdf/",
                {"template": {"layoutType": "classic"}},
                format="json",
            )
            self.assertEqual(res1.status_code, status.HTTP_200_OK)
            self.assertEqual(res1["Content-Type"], "application/pdf")
            self.assertTrue(res1.content.startswith(b"%PDF-"))
            self.assertEqual(spy_render.call_count, 1)

            res2 = self.client.post(
                f"/api/billing/sales-invoices/{inv.id}/pdf/",
                {"template": {"layoutType": "classic"}},
                format="json",
            )
            self.assertEqual(res2.status_code, status.HTTP_200_OK)
            self.assertEqual(res2.content, res1.content)
            self.assertEqual(spy_render.call_count, 1)

    def test_html_vector_pdf_strips_external_fonts_and_caches(self):
        from unittest.mock import patch
        from billing import html_pdf_service

        self._create_invoices(1)
        inv = SalesInvoice.objects.filter(created_by=self.tenant).first()
        html_with_gfont = (
            '<html><head>'
            '<link href="https://fonts.googleapis.com/css2?family=Inter&display=swap" rel="stylesheet">'
            '</head><body><div>Invoice</div></body></html>'
        )

        with patch(
            "billing.html_pdf_service.render_html_to_vector_pdf",
            return_value=b"%PDF-1.4 mock-vector",
        ) as mock_render:
            res1 = self.client.post(
                f"/api/billing/sales-invoices/{inv.id}/pdf/",
                {"html": html_with_gfont},
                format="json",
            )
            self.assertEqual(res1.status_code, status.HTTP_200_OK)
            self.assertEqual(res1.content, b"%PDF-1.4 mock-vector")
            self.assertEqual(mock_render.call_count, 1)
            passed_html = mock_render.call_args[0][0]
            self.assertNotIn("fonts.googleapis.com", passed_html)

            res2 = self.client.post(
                f"/api/billing/sales-invoices/{inv.id}/pdf/",
                {"html": html_with_gfont},
                format="json",
            )
            self.assertEqual(res2.status_code, status.HTTP_200_OK)
            self.assertEqual(res2.content, b"%PDF-1.4 mock-vector")
            self.assertEqual(mock_render.call_count, 1)

    def test_cdp_resolves_hostname_and_sends_localhost_host_header(self):
        from unittest.mock import MagicMock, patch
        from billing import html_pdf_service

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.__enter__ = lambda s: mock_resp
        mock_resp.__exit__ = lambda s, *a: None

        with patch("socket.gethostbyname", return_value="172.18.0.5") as mock_dns, \
             patch("urllib.request.urlopen", return_value=mock_resp) as mock_open:
            ok = html_pdf_service.is_cdp_available(host="chromium", port=9222)

        self.assertTrue(ok)
        mock_dns.assert_called_once_with("chromium")
        req_obj = mock_open.call_args[0][0]
        self.assertEqual(req_obj.full_url, "http://172.18.0.5:9222/json/version")
        self.assertEqual(req_obj.get_header("Host"), "localhost:9222")
