"""Tests for Multi-Warehouse, Batch Split Traceability, and Stock Transfer Controls."""
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Sum
from django.test import TestCase
from rest_framework.test import APIClient

from audit_log.models import AuditLog
from inventory.models import Product, ProductBatch, ProductMeta, StockPoint, StockTransfer, Warehouse
from ledger.models import GeneralLedgerEntry
from subscription.models import Plan, TenantSubscription
from users.models import User


class WarehouseBatchControlsTests(TestCase):
    def setUp(self):
        self.tenant = User.objects.create_user(
            username="wb_uat",
            email="wb_uat@cenvora.in",
            password="pw",
            role="admin",
            state="Odisha",
            gstin="21ABCDE1234F1Z5",
            business_name="Cenvora QA",
        )
        plan, _ = Plan.objects.get_or_create(code="pro", defaults={"name": "Pro", "monthly_price": 0})
        TenantSubscription.objects.create(
            tenant=self.tenant,
            plan=plan,
            status="active",
            current_period_end=date.today() + timedelta(days=365),
        )
        self.client = APIClient()
        self.client.force_authenticate(self.tenant)

        self.wh_bbsr = Warehouse.objects.create(
            name="Bhubaneswar Main",
            code="WH-BBSR",
            state="Odisha",
            warehouse_type="main",
            created_by=self.tenant,
        )
        self.wh_ctc = Warehouse.objects.create(
            name="Cuttack Godown",
            code="WH-CTC",
            state="Odisha",
            warehouse_type="godown",
            created_by=self.tenant,
        )
        self.wh_mum = Warehouse.objects.create(
            name="Mumbai Depot",
            code="WH-MUM",
            state="Maharashtra",
            warehouse_type="store",
            created_by=self.tenant,
        )
        self.wh_inactive = Warehouse.objects.create(
            name="Closed Godown",
            code="WH-OLD",
            state="Odisha",
            is_active=False,
            created_by=self.tenant,
        )

        self.product = Product.objects.create(
            name="QA Syrup",
            hsn_sac_code="300490",
            price=Decimal("100.00"),
            sale_price=Decimal("150.00"),
            tax=Decimal("12.00"),
            unit="pcs",
            stock=0,
            created_by=self.tenant,
        )
        ProductMeta.objects.create(
            product=self.product,
            track_batches=True,
            require_batch_dates=True,
        )
        self.batch = ProductBatch.objects.create(
            product=self.product,
            batch_number="B-100",
            manufacturing_date=date.today() - timedelta(days=10),
            expiry_date=date.today() + timedelta(days=180),
            cost_price=Decimal("100.00"),
            sale_price=Decimal("150.00"),
            quality_status="released",
        )
        self.quar_batch = ProductBatch.objects.create(
            product=self.product,
            batch_number="B-QUAR",
            manufacturing_date=date.today() - timedelta(days=5),
            expiry_date=date.today() + timedelta(days=90),
            cost_price=Decimal("100.00"),
            sale_price=Decimal("150.00"),
            quality_status="quarantine",
        )
        StockPoint.objects.create(warehouse=self.wh_bbsr, batch=self.batch, quantity=Decimal("40.000"))
        StockPoint.objects.create(warehouse=self.wh_bbsr, batch=self.quar_batch, quantity=Decimal("10.000"))

    def test_warehouse_code_uniqueness_and_gstin_state_autofill(self):
        res = self.client.post(
            "/api/inventory/warehouses/",
            {"name": "Dup", "code": "WH-BBSR"},
            format="json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("code", res.data)

        res2 = self.client.post(
            "/api/inventory/warehouses/",
            {"name": "Pune Hub", "code": "WH-PUN", "gstin": "27ABCDE1234F1Z5"},
            format="json",
        )
        self.assertEqual(res2.status_code, 201)
        self.assertEqual(res2.data["state"], "Maharashtra")

    def test_warehouse_delete_blocked_when_stock_exists_and_archive_works(self):
        res = self.client.delete(f"/api/inventory/warehouses/{self.wh_bbsr.id}/")
        self.assertEqual(res.status_code, 409)
        self.assertTrue(res.data.get("can_archive"))

        res_arch = self.client.post(
            f"/api/inventory/warehouses/{self.wh_bbsr.id}/archive/",
            {"reason": "Seasonal closure"},
            format="json",
        )
        self.assertEqual(res_arch.status_code, 200)
        self.wh_bbsr.refresh_from_db()
        self.assertFalse(self.wh_bbsr.is_active)
        self.assertEqual(self.wh_bbsr.archive_reason, "Seasonal closure")
        self.assertTrue(
            AuditLog.objects.filter(model_name="Warehouse", object_id=str(self.wh_bbsr.id), action="ARCHIVE").exists()
        )

        # Empty warehouse with no stock/transfers can be deleted
        empty_wh = Warehouse.objects.create(name="Temp", code="WH-TMP", created_by=self.tenant)
        res_del = self.client.delete(f"/api/inventory/warehouses/{empty_wh.id}/")
        self.assertEqual(res_del.status_code, 204)

    def test_batch_list_includes_stock_points_and_split_validations(self):
        res_list = self.client.get("/api/inventory/batches/")
        self.assertEqual(res_list.status_code, 200)
        rows = res_list.data.get("results", res_list.data)
        b_row = next(r for r in rows if r["id"] == str(self.batch.id))
        self.assertEqual(b_row["available_quantity"], 40.0)
        self.assertEqual(len(b_row["stock_points"]), 1)

        # Reject exp < mfg
        res_bad_date = self.client.post(
            "/api/inventory/batches/split/",
            {
                "batch_id": str(self.batch.id),
                "new_batch_number": "B-100-BAD",
                "split_quantity": "5",
                "manufacturing_date": str(date.today()),
                "expiry_date": str(date.today() - timedelta(days=1)),
            },
            format="json",
        )
        self.assertEqual(res_bad_date.status_code, 400)

        # Reject duplicate batch number cleanly (400, not 500)
        res_dup = self.client.post(
            "/api/inventory/batches/split/",
            {
                "batch_id": str(self.batch.id),
                "new_batch_number": "B-QUAR",
                "split_quantity": "5",
            },
            format="json",
        )
        self.assertEqual(res_dup.status_code, 400)

        # Valid decimal split with reason & quarantine status
        res_ok = self.client.post(
            "/api/inventory/batches/split/",
            {
                "batch_id": str(self.batch.id),
                "new_batch_number": "B-100-S1",
                "split_quantity": "12.5",
                "reason": "QA sample hold",
                "quality_status": "quarantine",
            },
            format="json",
        )
        self.assertEqual(res_ok.status_code, 201)
        child = ProductBatch.objects.get(id=res_ok.data["new_batch"])
        self.assertEqual(child.parent_batch_id, self.batch.id)
        self.assertEqual(child.quality_status, "quarantine")
        self.assertEqual(
            StockPoint.objects.get(warehouse=self.wh_bbsr, batch=self.batch).quantity,
            Decimal("27.500"),
        )
        self.assertEqual(
            StockPoint.objects.get(warehouse=self.wh_bbsr, batch=child).quantity,
            Decimal("12.500"),
        )
        self.assertTrue(
            AuditLog.objects.filter(model_name="ProductBatch", object_id=str(child.id), action="SPLIT").exists()
        )

    def test_transfer_blocks_inactive_quarantine_and_classifies_inter_intra_state(self):
        # Inactive destination blocked
        res_inactive = self.client.post(
            "/api/inventory/transfers/",
            {
                "source_warehouse": str(self.wh_bbsr.id),
                "destination_warehouse": str(self.wh_inactive.id),
                "items": [{"product": str(self.product.id), "batch": str(self.batch.id), "quantity": 5}],
            },
            format="json",
        )
        self.assertEqual(res_inactive.status_code, 400)

        # Quarantine batch blocked
        res_quar = self.client.post(
            "/api/inventory/transfers/",
            {
                "source_warehouse": str(self.wh_bbsr.id),
                "destination_warehouse": str(self.wh_ctc.id),
                "items": [{"product": str(self.product.id), "batch": str(self.quar_batch.id), "quantity": 2}],
            },
            format="json",
        )
        self.assertEqual(res_quar.status_code, 400)

        # Missing explicit batch for track_batches=True blocked
        res_no_batch = self.client.post(
            "/api/inventory/transfers/",
            {
                "source_warehouse": str(self.wh_bbsr.id),
                "destination_warehouse": str(self.wh_ctc.id),
                "items": [{"product": str(self.product.id), "quantity": 2}],
            },
            format="json",
        )
        self.assertEqual(res_no_batch.status_code, 400)

        # Inter-state same-GSTIN transfer (Odisha -> Maharashtra) + idempotency
        payload = {
            "source_warehouse": str(self.wh_bbsr.id),
            "destination_warehouse": str(self.wh_mum.id),
            "reason": "Regional replenishment",
            "reference_no": "REQ-01",
            "idempotency_key": "idem-uat-001",
            "items": [{"product": str(self.product.id), "batch": str(self.batch.id), "quantity": 10}],
        }
        res_prev = self.client.post("/api/inventory/transfers/preview/", payload, format="json")
        self.assertEqual(res_prev.status_code, 200)
        self.assertEqual(res_prev.data["classification"], "inter_state")

        res_tr1 = self.client.post("/api/inventory/transfers/", payload, format="json")
        self.assertEqual(res_tr1.status_code, 201)
        self.assertEqual(res_tr1.data["transfer_classification"], "inter_state")

        # Duplicate submission with same idempotency_key returns existing transfer without moving stock twice
        res_tr2 = self.client.post("/api/inventory/transfers/", payload, format="json")
        self.assertEqual(res_tr2.status_code, 201)
        self.assertEqual(res_tr2.data["id"], res_tr1.data["id"])

        # Reconciliation: warehouse totals == Product.stock, GL balanced
        self.product.refresh_from_db()
        sp_total = StockPoint.objects.filter(batch__product=self.product).aggregate(t=Sum("quantity"))["t"]
        self.assertEqual(sp_total, Decimal("50.000"))
        self.assertEqual(self.product.stock, Decimal("50.000"))

        gl = GeneralLedgerEntry.objects.filter(created_by=self.tenant, reference=res_tr1.data["challan_number"])
        self.assertEqual(gl.aggregate(d=Sum("debit"))["d"], gl.aggregate(c=Sum("credit"))["c"])

    def test_transfer_reversal_restores_balances_and_blocks_consumed_or_double(self):
        # Forward transfer: 15 pcs from Bhubaneswar -> Cuttack
        res_tr = self.client.post(
            "/api/inventory/transfers/",
            {
                "source_warehouse": str(self.wh_bbsr.id),
                "destination_warehouse": str(self.wh_ctc.id),
                "items": [{"product": str(self.product.id), "batch": str(self.batch.id), "quantity": 15}],
            },
            format="json",
        )
        self.assertEqual(res_tr.status_code, 201)
        tr_id = res_tr.data["id"]

        # Verify warehouse list exposes total_quantity
        res_wh = self.client.get("/api/inventory/warehouses/")
        self.assertEqual(res_wh.status_code, 200)
        wh_rows = res_wh.data.get("results", res_wh.data)
        ctc_row = next(w for w in wh_rows if w["id"] == str(self.wh_ctc.id))
        self.assertEqual(ctc_row["total_quantity"], 15.0)

        # Reverse transfer
        res_rev = self.client.post(
            f"/api/inventory/transfers/{tr_id}/reverse/",
            {"reason": "Wrong destination"},
            format="json",
        )
        self.assertEqual(res_rev.status_code, 200)
        self.assertEqual(res_rev.data["status"], "reversed")
        self.assertEqual(res_rev.data["reversal_reason"], "Wrong destination")
        self.assertEqual(
            StockPoint.objects.get(warehouse=self.wh_bbsr, batch=self.batch).quantity,
            Decimal("40.000"),
        )
        self.assertEqual(
            StockPoint.objects.get(warehouse=self.wh_ctc, batch=self.batch).quantity,
            Decimal("0.000"),
        )

        # Double reversal rejected
        res_double = self.client.post(
            f"/api/inventory/transfers/{tr_id}/reverse/",
            {"reason": "Again"},
            format="json",
        )
        self.assertEqual(res_double.status_code, 400)

        # Contra GL balanced
        rev_ref = f"REV-{res_tr.data['challan_number']}"
        contra = GeneralLedgerEntry.objects.filter(created_by=self.tenant, reference=rev_ref)
        self.assertEqual(contra.count(), 2)
        self.assertEqual(contra.aggregate(d=Sum("debit"))["d"], contra.aggregate(c=Sum("credit"))["c"])

        # Reversal blocked (409) when destination stock was consumed
        res_tr2 = self.client.post(
            "/api/inventory/transfers/",
            {
                "source_warehouse": str(self.wh_bbsr.id),
                "destination_warehouse": str(self.wh_ctc.id),
                "items": [{"product": str(self.product.id), "batch": str(self.batch.id), "quantity": 10}],
            },
            format="json",
        )
        self.assertEqual(res_tr2.status_code, 201)
        sp_ctc = StockPoint.objects.get(warehouse=self.wh_ctc, batch=self.batch)
        sp_ctc.quantity = Decimal("4.000")
        sp_ctc.save(update_fields=["quantity"])

        res_blocked = self.client.post(
            f"/api/inventory/transfers/{res_tr2.data['id']}/reverse/",
            {"reason": "Cannot reverse consumed"},
            format="json",
        )
        self.assertEqual(res_blocked.status_code, 409)
