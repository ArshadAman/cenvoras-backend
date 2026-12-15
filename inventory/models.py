import datetime
import uuid
from django.db import models
from django.db.models import Q
from django.core.validators import MinValueValidator
from django.conf import settings

# Create your models here.


def _invalidate_catalog_on_commit(tenant_ids):
    """R22: bulk .update() fires no signals, so stock changes made with F() expressions (credit notes,
    debit notes, challans, sync) left the 5-minute product-list cache (inventory.views, keyed by the
    tenant catalog version) serving old stock. Bump the tenant version after the transaction commits."""
    from django.db import transaction
    tenant_ids = {t for t in tenant_ids if t}
    if not tenant_ids:
        return

    def _bump():
        from inventory.views import invalidate_tenant_catalog
        for tid in tenant_ids:
            try:
                invalidate_tenant_catalog(tid)
            except Exception:
                pass
    transaction.on_commit(_bump)


class ProductQuerySet(models.QuerySet):
    def update(self, **kwargs):
        tenant_ids = set(self.values_list('created_by_id', flat=True).distinct()) if 'stock' in kwargs else ()
        rows = super().update(**kwargs)
        if tenant_ids:
            _invalidate_catalog_on_commit(tenant_ids)
        return rows


class StockPointQuerySet(models.QuerySet):
    def update(self, **kwargs):
        tenant_ids = (set(self.values_list('warehouse__created_by_id', flat=True).distinct())
                      if 'quantity' in kwargs else ())
        rows = super().update(**kwargs)
        if tenant_ids:
            _invalidate_catalog_on_commit(tenant_ids)
        return rows

class Product(models.Model):
    objects = ProductQuerySet.as_manager()
    UNIT_CHOICES = [
        ("pcs", "pcs"),
        ("kg", "kg"),
        ("g", "g"),
        ("mg", "mg"),
        ("l", "l"),
        ("ml", "ml"),
        ("cm", "cm"),
        ("m", "m"),
        ("mm", "mm"),
        ("box", "box"),
        ("pack", "pack"),
        ("dozen", "dozen"),
        ("other", "other"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item_code = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        db_index=True,
        help_text="User-defined unique product code / SKU per business"
    )
    name = models.CharField(max_length=255)
    hsn_sac_code = models.CharField(max_length=20, blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    manufacturer = models.CharField(max_length=255, blank=True, null=True, help_text="Product manufacturer or brand")
    internal_reference = models.CharField(max_length=100, blank=True, null=True, db_index=True, help_text="Internal alphanumeric reference code")
    unit = models.CharField(max_length=50, default="pcs")  # free-text; UNIT_CHOICES kept for UI hints only
    
    # Unit Conversion (Phase 4)
    secondary_unit = models.CharField(max_length=20, blank=True, null=True, help_text="e.g., Box")
    conversion_factor = models.PositiveIntegerField(default=1, help_text="1 Secondary Unit = X Primary Units")
    
    price = models.DecimalField(max_digits=14, decimal_places=4, default=0)
    sale_price = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True, default=None)
    tax = models.DecimalField(max_digits=5, decimal_places=2, default=0)  # GST %
    warranty_months = models.PositiveIntegerField(default=0, help_text="Warranty duration in months (0 = no warranty)")
    stock = models.DecimalField(max_digits=15, decimal_places=3, default=0, help_text="Global stock count (Cached, may be negative if sales exceed purchases)")
    low_stock_alert = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['created_by', 'item_code'],
                name='unique_tenant_product_item_code',
                condition=models.Q(item_code__isnull=False) & ~models.Q(item_code='')
            )
        ]
        indexes = [
            models.Index(fields=['created_by', 'is_active', 'name'], name='idx_prod_tenant_active_name'),
            models.Index(fields=['created_by', 'item_code'], name='idx_prod_tenant_itemcode'),
            models.Index(fields=['created_by', 'internal_reference'], name='idx_prod_tenant_intref'),
            models.Index(fields=['created_by', 'manufacturer'], name='idx_prod_tenant_mfr'),
            models.Index(fields=['created_by', 'updated_at'], name='idx_prod_tenant_updated'),
        ]

    def __str__(self):
        return self.name

    def recalculate_stock(self, save=True):
        """
        Recalculates cached product stock from authoritative StockPoints (Batches x Warehouses).
        Only overrides cached stock if batches or batch stock points exist, protecting unbatched products.
        Returns the updated stock count.
        """
        from django.db.models import Sum
        stock_points = StockPoint.objects.filter(batch__product=self)
        if self.batches.exists() or stock_points.exists():
            total = stock_points.aggregate(total=Sum('quantity'))['total'] or 0
            if self.stock != total:
                self.stock = total
                if save:
                    self.save(update_fields=['stock'])
                    # Retest item 3: save() fires no QuerySet.update(), so the stock journal / adjustment
                    # path left the 5-minute product list cache on the old total. Bump the catalog version.
                    _invalidate_catalog_on_commit({self.created_by_id})
        return self.stock

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.created_by_id:
            _invalidate_catalog_on_commit([self.created_by_id])

    def delete(self, *args, **kwargs):
        tenant_id = self.created_by_id
        res = super().delete(*args, **kwargs)
        if tenant_id:
            _invalidate_catalog_on_commit([tenant_id])
        return res

class Warehouse(models.Model):
    WAREHOUSE_TYPE_CHOICES = [
        ('main', 'Main Warehouse'),
        ('godown', 'Godown'),
        ('store', 'Retail Store'),
        ('cold_storage', 'Cold Storage'),
        ('transit', 'Transit Hub'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=30, blank=True, default='')
    address = models.TextField(blank=True, null=True)
    state = models.CharField(max_length=100, blank=True, default='')
    pincode = models.CharField(max_length=10, blank=True, default='', help_text="6-digit Indian pincode for e-Way Bill / e-Invoice")
    contact_person = models.CharField(max_length=100, blank=True, default='')
    phone = models.CharField(max_length=20, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    warehouse_type = models.CharField(max_length=20, choices=WAREHOUSE_TYPE_CHOICES, default='godown')
    is_active = models.BooleanField(default=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    archive_reason = models.TextField(blank=True, default='')
    gstin = models.CharField(max_length=15, blank=True, default='',
                             help_text="GSTIN this location is registered under; blank = the company GSTIN.")
    dl_number_20b = models.CharField(max_length=64, blank=True, default='',
                                     help_text="Drug License Form 20B (Wholesale/Retail) for this location")
    dl_number_21b = models.CharField(max_length=64, blank=True, default='',
                                     help_text="Drug License Form 21B (Wholesale/Retail) for this location")
    dl_expiry_date = models.DateField(null=True, blank=True,
                                      help_text="Drug License expiry date for this location")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['created_by', 'code'],
                condition=Q(code__gt=''),
                name='uniq_warehouse_code_per_tenant',
            )
        ]

    def __str__(self):
        return self.name

class ProductBatch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='batches')
    batch_number = models.CharField(max_length=50)
    expiry_date = models.DateField(null=True, blank=True)
    manufacturing_date = models.DateField(null=True, blank=True)
    
    # Batch-specific pricing (Marg parity)
    mrp = models.DecimalField(max_digits=14, decimal_places=4, default=0, help_text="Maximum Retail Price for this batch")
    cost_price = models.DecimalField(max_digits=14, decimal_places=4, default=0, help_text="Purchase cost for this batch")
    sale_price = models.DecimalField(max_digits=14, decimal_places=4, default=0, help_text="Selling price for this batch")
    rate_a = models.DecimalField(max_digits=14, decimal_places=4, default=0, help_text="Marg Rate A (Chemist / Retailer)")
    rate_b = models.DecimalField(max_digits=14, decimal_places=4, default=0, help_text="Marg Rate B (Semi-Wholesale / Sub-Stockist)")
    rate_c = models.DecimalField(max_digits=14, decimal_places=4, default=0, help_text="Marg Rate C (Hospital / Institutional)")
    notes = models.TextField(blank=True, null=True, help_text="Custom remarks for this batch")
    parent_batch = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='child_batches',
        help_text="Source batch if created via batch split",
    )
    quality_status = models.CharField(
        max_length=20, default='released',
        choices=[('released', 'Released'), ('quarantine', 'Quarantine')],
    )
    split_reason = models.CharField(max_length=255, blank=True, default='')
    
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['product', 'batch_number']
        ordering = ['expiry_date']  # Default to FEFO (First Expiry First Out)

    def save(self, *args, **kwargs):
        # Feature 24: Separator Batch — sanitize batch names
        import re
        if self.batch_number:
            self.batch_number = self.batch_number.strip()
            # Normalize multiple separators (---, ///, ___) to single dash
            self.batch_number = re.sub(r'[-_/\\]{2,}', '-', self.batch_number)
            # Remove leading/trailing separators
            self.batch_number = self.batch_number.strip('-_/')
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.product.name} - {self.batch_number} (Exp: {self.expiry_date})"

class StockPoint(models.Model):
    """
    Tracks quantity of a specific batch in a specific warehouse.
    This is the core of the Multi-Warehouse + Batch inventory system.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    batch = models.ForeignKey(ProductBatch, on_delete=models.CASCADE, related_name='stock_points')
    warehouse = models.ForeignKey(Warehouse, on_delete=models.CASCADE, related_name='stock_points')
    quantity = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    objects = StockPointQuerySet.as_manager()

    last_updated = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        try:
            creator_id = self.warehouse.created_by_id if self.warehouse_id else None
            if creator_id:
                _invalidate_catalog_on_commit([creator_id])
        except Exception:
            pass

    def delete(self, *args, **kwargs):
        try:
            creator_id = self.warehouse.created_by_id if self.warehouse_id else None
        except Exception:
            creator_id = None
        res = super().delete(*args, **kwargs)
        if creator_id:
            _invalidate_catalog_on_commit([creator_id])
        return res

    class Meta:
        unique_together = ('warehouse', 'batch')

    def __str__(self):
        return f"{self.warehouse.name} - {self.batch.product.name} ({self.batch.batch_number}): {self.quantity}"

class StockTransfer(models.Model):
    CLASSIFICATION_CHOICES = [
        ('intra_state', 'Intra-State (Same GSTIN)'),
        ('inter_state', 'Inter-State (Same GSTIN)'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source_warehouse = models.ForeignKey(Warehouse, related_name='transfers_out', on_delete=models.PROTECT)
    destination_warehouse = models.ForeignKey(Warehouse, related_name='transfers_in', on_delete=models.PROTECT)
    transfer_date = models.DateField(default=datetime.date.today)
    status = models.CharField(
        max_length=20,
        default='completed',
        choices=[('pending', 'Pending'), ('completed', 'Completed'), ('reversed', 'Reversed')],
    )
    notes = models.TextField(blank=True, null=True)
    reason = models.CharField(max_length=255, blank=True, default='')
    reference_no = models.CharField(max_length=64, blank=True, default='')
    transfer_classification = models.CharField(max_length=20, choices=CLASSIFICATION_CHOICES, default='intra_state')
    idempotency_key = models.CharField(max_length=64, blank=True, default='')
    reversed_at = models.DateTimeField(null=True, blank=True)
    reversed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='reversed_transfers',
    )
    reversal_reason = models.CharField(max_length=255, blank=True, default='')
    # UAT P1 #15: same-GSTIN transfer = delivery challan at weighted-average cost, no GST.
    challan_number = models.CharField(max_length=30, blank=True, default='')
    total_value = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['created_by', 'idempotency_key'],
                condition=Q(idempotency_key__gt=''),
                name='uniq_transfer_idempotency_per_tenant',
            )
        ]

    def __str__(self):
        return f"Transfer {self.id} ({self.source_warehouse} -> {self.destination_warehouse})"

class StockTransferItem(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    transfer = models.ForeignKey(StockTransfer, related_name='items', on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    batch = models.ForeignKey(ProductBatch, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=15, decimal_places=3, validators=[MinValueValidator(0)])
    rate = models.DecimalField(max_digits=14, decimal_places=2, default=0, help_text="Weighted-average cost per unit")
    value = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    def __str__(self):
        return f"{self.product.name} ({self.quantity})"


# Import Sidecar Models to ensure they are registered
# Import Sidecar Models to ensure they are registered
from .models_sidecar import ProductMeta, ProductBatchMeta, BillOfMaterial, StockJournal, StockJournalItem
from .models_pricing import PriceList, PriceListItem, Scheme
