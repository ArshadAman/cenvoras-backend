"""Idempotent UAT seed command for multi-warehouse, batch split, and transfer QA."""
from datetime import date, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction

from inventory.models import Product, ProductBatch, ProductMeta, StockPoint, Warehouse
from inventory.stock_sync import reconcile_product_stock
from users.models import User


class Command(BaseCommand):
    help = "Seed an idempotent multi-warehouse and batch UAT dataset for a tenant."

    def add_arguments(self, parser):
        parser.add_argument(
            "--username",
            type=str,
            default="",
            help="Target tenant username (defaults to first active admin user).",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        username = (options.get("username") or "").strip()
        if username:
            tenant = User.objects.filter(username=username).first()
        else:
            tenant = User.objects.filter(is_active=True).order_by("id").first()

        if tenant is None:
            self.stderr.write(self.style.ERROR("No matching user/tenant found."))
            return

        wh_specs = [
            {
                "code": "UAT-BBSR",
                "name": "UAT WH Bhubaneswar",
                "state": "Odisha",
                "gstin": getattr(tenant, "gstin", "") or "",
                "warehouse_type": "main",
                "is_active": True,
                "address": "Plot 1, Bhubaneswar",
            },
            {
                "code": "UAT-CTC",
                "name": "UAT WH Cuttack",
                "state": "Odisha",
                "gstin": getattr(tenant, "gstin", "") or "",
                "warehouse_type": "godown",
                "is_active": True,
                "address": "Plot 2, Cuttack",
            },
            {
                "code": "UAT-MUM",
                "name": "UAT WH Mumbai Branch",
                "state": "Maharashtra",
                "gstin": getattr(tenant, "gstin", "") or "",
                "warehouse_type": "store",
                "is_active": True,
                "address": "Andheri East, Mumbai",
            },
            {
                "code": "UAT-OLD",
                "name": "UAT WH Archived",
                "state": "Odisha",
                "gstin": getattr(tenant, "gstin", "") or "",
                "warehouse_type": "godown",
                "is_active": False,
                "archive_reason": "UAT archived warehouse fixture",
                "address": "Closed Depot",
            },
        ]

        warehouses = {}
        for spec in wh_specs:
            wh, _ = Warehouse.objects.update_or_create(
                created_by=tenant,
                code=spec["code"],
                defaults=spec,
            )
            warehouses[spec["code"]] = wh

        today = date.today()
        products_spec = [
            {
                "item_code": "UAT-BATCH-01",
                "name": "UAT Pharma Syrup",
                "hsn_sac_code": "300490",
                "unit": "pcs",
                "price": Decimal("120.00"),
                "sale_price": Decimal("180.00"),
                "tax": Decimal("12.00"),
                "track_batches": True,
                "require_batch_dates": True,
            },
            {
                "item_code": "UAT-BATCH-02",
                "name": "UAT Bulk Granules",
                "hsn_sac_code": "390110",
                "unit": "kg",
                "price": Decimal("85.00"),
                "sale_price": Decimal("110.00"),
                "tax": Decimal("18.00"),
                "track_batches": True,
                "require_batch_dates": False,
            },
        ]

        for pspec in products_spec:
            track_batches = pspec.pop("track_batches")
            require_dates = pspec.pop("require_batch_dates")
            product, _ = Product.objects.update_or_create(
                created_by=tenant,
                item_code=pspec["item_code"],
                defaults=pspec,
            )
            ProductMeta.objects.update_or_create(
                product=product,
                defaults={
                    "track_batches": track_batches,
                    "require_batch_dates": require_dates,
                },
            )

            b_rel, _ = ProductBatch.objects.get_or_create(
                product=product,
                batch_number=f"{pspec['item_code']}-REL-01",
                defaults={
                    "manufacturing_date": today - timedelta(days=30),
                    "expiry_date": today + timedelta(days=330),
                    "cost_price": product.price,
                    "sale_price": product.sale_price,
                    "quality_status": "released",
                },
            )
            b_quar, _ = ProductBatch.objects.get_or_create(
                product=product,
                batch_number=f"{pspec['item_code']}-QUAR-01",
                defaults={
                    "manufacturing_date": today - timedelta(days=10),
                    "expiry_date": today + timedelta(days=180),
                    "cost_price": product.price,
                    "sale_price": product.sale_price,
                    "quality_status": "quarantine",
                },
            )

            StockPoint.objects.get_or_create(
                warehouse=warehouses["UAT-BBSR"],
                batch=b_rel,
                defaults={"quantity": Decimal("50.000")},
            )
            StockPoint.objects.get_or_create(
                warehouse=warehouses["UAT-CTC"],
                batch=b_rel,
                defaults={"quantity": Decimal("25.000")},
            )
            StockPoint.objects.get_or_create(
                warehouse=warehouses["UAT-BBSR"],
                batch=b_quar,
                defaults={"quantity": Decimal("10.000")},
            )
            reconcile_product_stock(product, save=True)

        self.stdout.write(
            self.style.SUCCESS(f"Seeded UAT warehouse & batch dataset for tenant '{tenant.username}'.")
        )
