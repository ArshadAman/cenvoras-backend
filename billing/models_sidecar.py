from django.db import models
from django.core.validators import MinValueValidator
from django.conf import settings
import uuid
from .models import SalesInvoice, Customer
from inventory.models import Product, Warehouse, ProductBatch

# =============================================================================
# SIDECAR MODELS (Module 3 - Party & CRM Engine)
# =============================================================================

class PartyMeta(models.Model):
    """
    Sidecar for Customer. Stores CRM & extra financial info.
    Ref: Features 13 (Credit Limit - in core), 28 (Loyalty), 49 (Category)
    """
    customer = models.OneToOneField(Customer, on_delete=models.CASCADE, related_name='meta')
    
    # Feature 28: Loyalty Points
    loyalty_points = models.PositiveIntegerField(default=0, help_text="Accrued loyalty points")
    
    # Feature 49: Party Category
    PARTY_CATEGORY_CHOICES = [
        ('retailer', 'Retailer'),
        ('wholesaler', 'Wholesaler'),
        ('distributor', 'Distributor'),
        ('consumer', 'End Consumer'),
    ]
    party_category = models.CharField(
        max_length=20, 
        choices=PARTY_CATEGORY_CHOICES, 
        default='consumer',
        help_text="Classification for pricing and reporting"
    )
    
    # Financials
    credit_days = models.PositiveIntegerField(default=0, help_text="Default payment terms in days")
    gst_type = models.CharField(
        max_length=20, 
        choices=[('registered', 'Registered'), ('unregistered', 'Unregistered'), ('composite', 'Composite')],
        default='unregistered'
    )
    
    # Contact
    whatsapp_number = models.CharField(max_length=20, blank=True, null=True)
    
    # Customer section format preferences
    preview_templates = models.JSONField(
        default=dict,
        blank=True,
        help_text="Customer-specific preview template format per section, e.g. {'sales_invoice': 'classic', 'quotation': 'service'}"
    )
    
    # Multiple saved shipping addresses for customer
    shipping_addresses = models.JSONField(
        default=list,
        blank=True,
        help_text="List of saved shipping addresses for this customer"
    )

    def __str__(self):
        return f"Meta for {self.customer.name}"


# =============================================================================
# SIDECAR MODELS (Module 2 - Transaction Extensions)
# =============================================================================

class TransactionMeta(models.Model):
    """
    Sidecar for SalesInvoice. Stores approvals, settings, and extra tags.
    Ref: Features 41, 42, 81, 82
    """
    invoice = models.OneToOneField(SalesInvoice, on_delete=models.CASCADE, related_name='meta')
    
    # Feature 42: Approval System
    status = models.CharField(
        max_length=20, 
        choices=[('pending', 'Pending'), ('approved', 'Approved'), ('rejected', 'Rejected')],
        default='approved', # Default to approved for speed, unless config changes
        help_text="Approval status for printing"
    )
    
    # Feature 81: Home Delivery
    delivery_status = models.CharField(
        max_length=20,
        choices=[('pending', 'Pending'), ('out_for_delivery', 'Out for Delivery'), ('delivered', 'Delivered')],
        default='pending'
    )
    delivery_boy = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='deliveries')
    
    # Feature 82: Bill Tagging & Feature 41: Print Coords (can be part of settings or per bill)
    tags = models.JSONField(default=list, blank=True, help_text="Tags like 'Urgent', 'Morning Delivery'")
    
    # Selected bank account for this bill
    bank_account_id = models.CharField(max_length=50, blank=True, null=True, help_text="ID of bank account selected for this invoice")
    template_id = models.CharField(max_length=50, blank=True, null=True, help_text="ID of preview template/format selected for this invoice")
    linked_challans = models.JSONField(
        default=list,
        blank=True,
        help_text="Challan numbers and dates attached to this invoice, e.g. [{challan_number, challan_date}]",
    )

    def __str__(self):
        return f"Meta for {self.invoice.invoice_number}"

class InvoiceSettings(models.Model):
    """
    Feature 41: Configurable Invoice.
    Stores print coordinates and template settings.
    """
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='invoice_settings')
    
    # Print Coordinates (X, Y offsets in mm or pixels)
    print_offset_x = models.IntegerField(default=0)
    print_offset_y = models.IntegerField(default=0)
    
    # Template
    template_name = models.CharField(max_length=50, default='standard_a4')
    
    # Extra text
    terms_conditions = models.TextField(blank=True)
    header_text = models.TextField(blank=True)
    footer_text = models.TextField(blank=True)

    # Sales item table preferences (form + print)
    show_item_description = models.BooleanField(default=True)
    show_item_hsn = models.BooleanField(default=True)
    show_item_batch = models.BooleanField(default=True)
    require_item_batch = models.BooleanField(default=False)
    show_item_free_quantity = models.BooleanField(default=True)
    show_item_discount = models.BooleanField(default=True)
    show_item_tax = models.BooleanField(default=True)
    show_item_manufacturer = models.BooleanField(default=True)
    show_item_storage_condition = models.BooleanField(default=False)
    show_item_internal_reference = models.BooleanField(default=False)
    show_item_purchase_price = models.BooleanField(default=False)

    # Cenvora footer on printed invoices (staff-gated toggle grant)
    show_cenvora_footer = models.BooleanField(
        default=True,
        help_text="Show 'Made with Cenvora' footer on invoices. Default True for non-business plans.",
    )
    allow_cenvora_footer_toggle = models.BooleanField(
        default=False,
        help_text="When True, tenant may turn show_cenvora_footer on/off. Only staff/superuser may set this.",
    )
    
    def __str__(self):
        return f"Invoice Settings for {self.user}"


class TenantLearnedHsnGst(models.Model):
    """HSN → GST rate pairs learned from a tenant's invoice/purchase lines."""
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='learned_hsn_gst',
    )
    hsn_code = models.CharField(max_length=20, db_index=True)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    usage_count = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('tenant', 'hsn_code')]
        indexes = [
            models.Index(fields=['tenant', 'hsn_code'], name='billing_ten_tenant__7de794_idx'),
        ]
        ordering = ['-usage_count', '-updated_at']

    def __str__(self):
        return f"{self.hsn_code} → {self.gst_rate}% ({self.tenant_id})"

# =============================================================================
# NEW VOUCHER TYPES (Non-Accounting)
# =============================================================================

class SalesOrder(models.Model):
    """
    Feature 4: Order & Challan.
    Step 1: Order received. No Stock impact.
    Feature 78: Order CRM (Kanban stages).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order_number = models.CharField(max_length=100)
    date = models.DateField()
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, null=True, blank=True)
    customer_name = models.CharField(max_length=255, null=True, blank=True)
    customer_address = models.TextField(blank=True, null=True)
    customer_gstin = models.CharField(max_length=15, blank=True, null=True)
    due_date = models.DateField(null=True, blank=True)
    delivery_address = models.TextField(blank=True, null=True)
    place_of_supply = models.CharField(max_length=50, blank=True, null=True)
    round_off = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    
    # Feature 78: Stages
    stage = models.CharField(
        max_length=50, 
        default='new', 
        choices=[('new', 'New'), ('packed', 'Packed'), ('shipped', 'Shipped'), ('completed', 'Completed'), ('cancelled', 'Cancelled')]
    )
    
    total_amount = models.DecimalField(max_digits=12, decimal_places=2)
    round_off = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    additional_charges = models.JSONField(default=list, blank=True, help_text="Miscellaneous expenses such as freight, packing, forwarding, loading, etc.")
    notes = models.TextField(blank=True)
    po_number = models.CharField(max_length=100, blank=True, null=True, help_text="Customer PO Number")
    po_date = models.DateField(null=True, blank=True, help_text="Customer PO Date")
    source_quotation = models.ForeignKey(
        'billing.Quotation',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sales_orders',
        help_text="Original quotation this order was converted from"
    )
    bank_account_id = models.CharField(max_length=50, blank=True, null=True, help_text="ID of bank account selected for this order")
    template_id = models.CharField(max_length=50, blank=True, null=True, help_text="ID of preview template/format selected for this order")
    
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    def delete(self, *args, **kwargs):
        from billing.models_sidecar import DeliveryChallan
        from billing.models import SalesInvoice
        from django.core.exceptions import ValidationError
        has_challans = DeliveryChallan.objects.filter(sales_order=self).exists()
        has_invoices = SalesInvoice.objects.filter(
            models.Q(source_sales_order=self) | models.Q(po_number=self.order_number, created_by=self.created_by)
        ).exists()
        if has_challans or has_invoices:
            raise ValidationError("Cannot delete Sales Order because a Delivery Challan or Sales Invoice has already been generated from it.")

        if self.source_quotation:
            try:
                q = self.source_quotation
                other_orders = SalesOrder.objects.filter(source_quotation=q).exclude(pk=self.pk).exists()
                if not other_orders:
                    has_pending = q.items.filter(approval_status='pending').exists()
                    q.status = 'pending' if has_pending else 'approved'
                    q.save(update_fields=['status'])
                    q.items.update(converted_to_order=False)
            except Exception:
                pass
        return super().delete(*args, **kwargs)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['created_by', 'order_number'],
                name='uniq_order_number_per_tenant',
                condition=~models.Q(order_number=''),
            ),
        ]

    def __str__(self):
        cust_display = self.customer_name or (self.customer.name if self.customer else 'Unknown')
        return f"SO: {self.order_number} ({cust_display})"

class SalesOrderItem(models.Model):
    order = models.ForeignKey(SalesOrder, related_name='items', on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.PROTECT, null=True, blank=True)
    row_type = models.CharField(max_length=20, default='item', help_text="Type of row: 'item' or 'note'")
    quantity = models.DecimalField(max_digits=15, decimal_places=3, default=1, validators=[MinValueValidator(0)])
    dispatched_quantity = models.DecimalField(max_digits=15, decimal_places=3, default=0, help_text="Quantity dispatched / fulfilled", validators=[MinValueValidator(0)])
    free_quantity = models.DecimalField(max_digits=15, decimal_places=3, default=0, validators=[MinValueValidator(0)])
    unit = models.CharField(max_length=20, blank=True, null=True)
    hsn_sac_code = models.CharField(max_length=20, blank=True, null=True)
    price = models.DecimalField(max_digits=14, decimal_places=4, default=0)
    discount = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    description = models.TextField(blank=True, default='', help_text="Custom item description / note")
    source_item_id = models.CharField(max_length=64, null=True, blank=True, help_text="ID of source QuotationItem")
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['sort_order', 'id']

    @property
    def pending_quantity(self):
        return max(0, self.quantity - (self.dispatched_quantity or 0))

    @property
    def is_fulfilled(self):
        return (self.dispatched_quantity or 0) >= self.quantity

class DeliveryChallan(models.Model):
    """
    Feature 4: Order & Challan.
    Step 2: Goods delivered. Stock REDUCED. No Financial Impact (Ledger).
    Feature 38: Auto-Generate Bill (Convert Challan -> Bill).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    challan_number = models.CharField(max_length=100)
    date = models.DateField()
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, null=True, blank=True)
    customer_name = models.CharField(max_length=255, null=True, blank=True)
    customer_address = models.TextField(blank=True, null=True)
    customer_gstin = models.CharField(max_length=15, blank=True, null=True)
    
    delivery_address = models.TextField(blank=True, null=True)
    vehicle_number = models.CharField(max_length=50, blank=True, null=True)
    transport_mode = models.CharField(max_length=50, blank=True, null=True)
    eway_bill_number = models.CharField(max_length=50, blank=True, null=True)
    
    po_number = models.CharField(max_length=100, blank=True, null=True)
    po_date = models.DateField(null=True, blank=True)
    
    sales_order = models.ForeignKey(SalesOrder, on_delete=models.SET_NULL, null=True, blank=True, related_name='delivery_challans')
    warehouse = models.ForeignKey(Warehouse, on_delete=models.SET_NULL, null=True, blank=True, help_text="Warehouse from where goods are dispatched")
    
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    round_off = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    additional_charges = models.JSONField(default=list, blank=True, help_text="Miscellaneous expenses such as freight, packing, forwarding, loading, etc.")
    
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('open', 'Open'),
        ('billed', 'Billed'),
        ('cancelled', 'Cancelled'),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='open')
    is_billed = models.BooleanField(default=False, help_text="True if converted to SalesInvoice")
    converted_invoice = models.ForeignKey(
        'billing.SalesInvoice',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='source_delivery_challans'
    )
    notes = models.TextField(blank=True, null=True)
    bank_account_id = models.CharField(max_length=50, blank=True, null=True, help_text="ID of bank account selected for this challan")
    template_id = models.CharField(max_length=50, blank=True, null=True, help_text="ID of preview template/format selected for this challan")
    
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['created_by', 'challan_number']),
            models.Index(fields=['created_by', 'date']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['created_by', 'challan_number'],
                name='uniq_challan_number_per_tenant',
                condition=~models.Q(challan_number=''),
            ),
        ]

    def __str__(self):
        cname = self.customer.name if self.customer else (self.customer_name or "Unknown")
        return f"DC: {self.challan_number} ({cname})"

class DeliveryChallanItem(models.Model):
    challan = models.ForeignKey(DeliveryChallan, related_name='items', on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.PROTECT, null=True, blank=True)
    row_type = models.CharField(max_length=20, default='item', help_text="Type of row: 'item' or 'note'")
    batch = models.ForeignKey(ProductBatch, on_delete=models.SET_NULL, null=True, blank=True, help_text="Specific batch being dispatched")
    hsn_sac_code = models.CharField(max_length=20, blank=True, null=True)
    quantity = models.DecimalField(max_digits=15, decimal_places=3, default=1, validators=[MinValueValidator(0)])
    free_quantity = models.DecimalField(max_digits=15, decimal_places=3, default=0, help_text="Free/sample quantity dispatched", validators=[MinValueValidator(0)])
    unit = models.CharField(max_length=20, blank=True, null=True)
    price = models.DecimalField(max_digits=14, decimal_places=4, default=0)
    discount = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    description = models.TextField(blank=True, default='', help_text="Custom item description / note")
    source_item_id = models.CharField(max_length=64, null=True, blank=True, help_text="ID of source SalesOrderItem")
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['sort_order', 'id']

    def __str__(self):
        prod_name = self.product.name if self.product else (self.description or 'Note')
        return f"{prod_name} x{self.quantity}"

class PurchaseIndent(models.Model):
    """
    Feature 9: Purchase Indent.
    "Wishlist" mode. No stock impact.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    date = models.DateField()
    description = models.TextField(help_text="Reason for indent e.g. 'Low stock for Diwali'")
    status = models.CharField(max_length=20, default='open', choices=[('open', 'Open'), ('ordered', 'Ordered')])
    
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

class PurchaseIndentItem(models.Model):
    indent = models.ForeignKey(PurchaseIndent, related_name='items', on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    required_quantity = models.DecimalField(max_digits=15, decimal_places=3, validators=[MinValueValidator(0)])


class Quotation(models.Model):
    """
    Separate entity from SalesInvoice.
    Used before SalesOrder conversion workflow.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, null=True, blank=True)
    customer_name = models.CharField(max_length=255, null=True, blank=True)
    customer_address = models.TextField(blank=True, null=True)
    quotation_number = models.CharField(max_length=100)
    quotation_date = models.DateField()
    due_date = models.DateField(null=True, blank=True)
    po_number = models.CharField(max_length=100, blank=True, null=True)
    po_date = models.DateField(null=True, blank=True)
    delivery_address = models.TextField(blank=True, null=True)

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('partially_converted', 'Partially Converted'),
        ('converted', 'Converted'),
    ]
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='draft')

    place_of_supply = models.CharField(max_length=2, blank=True, null=True)
    gst_treatment = models.CharField(max_length=50, blank=True, null=True)
    journal = models.CharField(max_length=50, default='Quotation')
    warehouse = models.ForeignKey(Warehouse, on_delete=models.SET_NULL, null=True, blank=True)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    round_off = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    additional_charges = models.JSONField(default=list, blank=True, help_text="Miscellaneous expenses such as freight, packing, forwarding, loading, etc.")
    bank_account_id = models.CharField(max_length=50, blank=True, null=True, help_text="ID of bank account selected for this quotation")
    template_id = models.CharField(max_length=50, blank=True, null=True, help_text="ID of preview template/format selected for this quotation")

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['created_by', 'quotation_number'],
                name='uniq_quotation_number_per_tenant',
                condition=~models.Q(quotation_number=''),
            ),
        ]

    def __str__(self):
        return f"QT: {self.quotation_number} ({self.customer_name or 'Unknown'})"


class QuotationItem(models.Model):
    quotation = models.ForeignKey(Quotation, related_name='items', on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.PROTECT, null=True, blank=True)
    row_type = models.CharField(max_length=20, default='item', help_text="Type of row: 'item' or 'note'")
    quantity = models.DecimalField(max_digits=15, decimal_places=3, default=1, validators=[MinValueValidator(0)])
    free_quantity = models.DecimalField(max_digits=15, decimal_places=3, default=0, validators=[MinValueValidator(0)])
    unit = models.CharField(max_length=20, blank=True, null=True)
    price = models.DecimalField(max_digits=14, decimal_places=4, default=0)
    discount = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    hsn_sac_code = models.CharField(max_length=20, blank=True, null=True)
    batch = models.ForeignKey('inventory.ProductBatch', on_delete=models.SET_NULL, null=True, blank=True)
    description = models.TextField(blank=True, default='', help_text="Custom item description / note")
    source_item_id = models.CharField(max_length=64, null=True, blank=True, help_text="ID of upstream item if applicable")
    sort_order = models.PositiveIntegerField(default=0)
    approval_status = models.CharField(
        max_length=20,
        choices=[('pending', 'Pending'), ('approved', 'Approved'), ('rejected', 'Rejected')],
        default='approved'
    )
    converted_to_order = models.BooleanField(default=False)

    class Meta:
        ordering = ['sort_order', 'id']


# =============================================================================
# E-WAY BILL & E-INVOICE (PeriOne Sandbox Demo Mode + Live Production)
# =============================================================================

class EWayBill(models.Model):
    """E-Way Bill / e-Way Challan record supporting Invoices, Delivery Challans, and Stock Transfers."""

    DOC_TYPE_CHOICES = [
        ('INV', 'Tax Invoice'),
        ('CHL', 'Delivery Challan'),
        ('BIL', 'Bill of Supply'),
        ('CRN', 'Credit Note'),
        ('DBN', 'Debit Note'),
        ('OTH', 'Others'),
    ]
    TRANS_MODE_CHOICES = [
        ('1', 'Road'),
        ('2', 'Rail'),
        ('3', 'Air'),
        ('4', 'Ship'),
    ]
    VEHICLE_TYPE_CHOICES = [
        ('R', 'Regular'),
        ('O', 'ODC'),
    ]
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('submitting', 'Submitting'),
        ('generated', 'Generated'),
        ('cancelled', 'Cancelled'),
        ('expired', 'Expired'),
        ('failed', 'Failed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice = models.ForeignKey(
        SalesInvoice, on_delete=models.CASCADE, related_name='eway_bills', null=True, blank=True
    )
    delivery_challan = models.ForeignKey(
        'DeliveryChallan', on_delete=models.CASCADE, related_name='eway_bills', null=True, blank=True
    )
    stock_transfer = models.ForeignKey(
        'inventory.StockTransfer', on_delete=models.CASCADE, related_name='eway_bills', null=True, blank=True
    )
    credit_note = models.ForeignKey(
        'CreditNote', on_delete=models.CASCADE, related_name='eway_bills', null=True, blank=True
    )
    debit_note = models.ForeignKey(
        'DebitNote', on_delete=models.CASCADE, related_name='eway_bills', null=True, blank=True
    )
    purchase_bill = models.ForeignKey(
        'PurchaseBill', on_delete=models.CASCADE, related_name='eway_bills', null=True, blank=True
    )

    eway_bill_number = models.CharField(max_length=50, blank=True, db_index=True, help_text="Generated e-way bill number")
    doc_type = models.CharField(max_length=10, choices=DOC_TYPE_CHOICES, default='INV')
    supply_type = models.CharField(max_length=2, default='O', help_text='O=Outward, I=Inward')
    sub_supply_type = models.CharField(max_length=4, default='1', help_text='1=Supply, 4=Job Work, 5=For Own Use, etc.')

    vehicle_number = models.CharField(max_length=20, blank=True)
    vehicle_type = models.CharField(max_length=2, choices=VEHICLE_TYPE_CHOICES, default='R')
    trans_mode = models.CharField(max_length=2, choices=TRANS_MODE_CHOICES, default='1')
    transporter_name = models.CharField(max_length=100, blank=True)
    transporter_id = models.CharField(max_length=20, blank=True, help_text="GSTIN of transporter")
    trans_doc_no = models.CharField(max_length=50, blank=True)
    trans_doc_date = models.CharField(max_length=20, blank=True)
    distance_km = models.PositiveIntegerField(default=0)

    is_demo = models.BooleanField(default=True, db_index=True, help_text="True when created in Sandbox Demo Mode")
    idempotency_key = models.CharField(max_length=160, blank=True, default='', db_index=True)
    version = models.PositiveIntegerField(default=1, help_text="Optimistic locking version")

    generated_at = models.DateTimeField(null=True, blank=True)
    valid_until = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=255, blank=True, default='')

    from_pincode = models.CharField(max_length=10, blank=True, default='')
    to_pincode = models.CharField(max_length=10, blank=True, default='')
    last_error = models.TextField(blank=True, default='')

    status = models.CharField(max_length=20, default='draft', choices=STATUS_CHOICES, db_index=True)
    raw_response = models.JSONField(default=dict, blank=True)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='eway_bills')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['created_by', 'is_demo', 'status']),
            models.Index(fields=['created_by', 'status', '-created_at', '-id']),
            models.Index(fields=['created_by', 'idempotency_key']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['invoice'],
                condition=models.Q(invoice__isnull=False, status__in=['draft', 'submitting', 'generated']),
                name='uniq_active_ewb_per_invoice',
            ),
            models.UniqueConstraint(
                fields=['delivery_challan'],
                condition=models.Q(delivery_challan__isnull=False, status__in=['draft', 'submitting', 'generated']),
                name='uniq_active_ewb_per_challan',
            ),
            models.UniqueConstraint(
                fields=['stock_transfer'],
                condition=models.Q(stock_transfer__isnull=False, status__in=['draft', 'submitting', 'generated']),
                name='uniq_active_ewb_per_transfer',
            ),
            models.UniqueConstraint(
                fields=['credit_note'],
                condition=models.Q(credit_note__isnull=False, status__in=['draft', 'submitting', 'generated']),
                name='uniq_active_ewb_per_credit_note',
            ),
            models.UniqueConstraint(
                fields=['debit_note'],
                condition=models.Q(debit_note__isnull=False, status__in=['draft', 'submitting', 'generated']),
                name='uniq_active_ewb_per_debit_note',
            ),
            models.UniqueConstraint(
                fields=['purchase_bill'],
                condition=models.Q(purchase_bill__isnull=False, status__in=['draft', 'submitting', 'generated']),
                name='uniq_active_ewb_per_purchase_bill',
            ),
        ]

    @property
    def source_document_number(self):
        if self.invoice_id and self.invoice:
            return self.invoice.invoice_number
        if self.delivery_challan_id and self.delivery_challan:
            return self.delivery_challan.challan_number
        if self.stock_transfer_id and self.stock_transfer:
            return str(self.stock_transfer.transfer_number or self.stock_transfer_id)[:24]
        if self.credit_note_id and self.credit_note:
            return self.credit_note.credit_note_number
        if self.debit_note_id and self.debit_note:
            return self.debit_note.debit_note_number
        if self.purchase_bill_id and self.purchase_bill:
            return getattr(self.purchase_bill, 'bill_number', '') or str(self.purchase_bill_id)[:24]
        return 'DEMO-SAMPLE'

    def __str__(self):
        return f"E-Way Bill: {self.eway_bill_number or 'Draft'} ({self.doc_type}, demo={self.is_demo})"


class EInvoice(models.Model):
    """e-Invoice (IRN) record supporting Sandbox Demo Mode and Live Production."""

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('submitting', 'Submitting'),
        ('generated', 'Generated'),
        ('cancelled', 'Cancelled'),
        ('failed', 'Failed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name='e_invoices', null=True, blank=True)
    credit_note = models.ForeignKey('CreditNote', on_delete=models.CASCADE, related_name='e_invoices', null=True, blank=True)
    debit_note = models.ForeignKey('DebitNote', on_delete=models.CASCADE, related_name='e_invoices', null=True, blank=True)

    irn = models.CharField(max_length=100, blank=True, db_index=True, help_text="Invoice Reference Number from NIC")
    ack_number = models.CharField(max_length=50, blank=True)
    ack_date = models.DateTimeField(null=True, blank=True)

    signed_invoice = models.JSONField(default=dict, blank=True, help_text="Signed JSON from NIC")
    qr_code_data = models.TextField(blank=True, help_text="QR code data string")

    is_demo = models.BooleanField(default=True, db_index=True)
    idempotency_key = models.CharField(max_length=160, blank=True, default='', db_index=True)
    version = models.PositiveIntegerField(default=1)

    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=255, blank=True, default='')
    last_error = models.TextField(blank=True, default='')

    status = models.CharField(max_length=20, default='pending', choices=STATUS_CHOICES, db_index=True)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='e_invoices')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['created_by', 'is_demo', 'status']),
            models.Index(fields=['created_by', 'idempotency_key']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['invoice'],
                condition=models.Q(invoice__isnull=False, status__in=['pending', 'submitting', 'generated']),
                name='uniq_active_einvoice_per_invoice',
            ),
            models.UniqueConstraint(
                fields=['credit_note'],
                condition=models.Q(credit_note__isnull=False, status__in=['pending', 'submitting', 'generated']),
                name='uniq_active_einvoice_per_credit_note',
            ),
            models.UniqueConstraint(
                fields=['debit_note'],
                condition=models.Q(debit_note__isnull=False, status__in=['pending', 'submitting', 'generated']),
                name='uniq_active_einvoice_per_debit_note',
            ),
        ]

    def __str__(self):
        ref = (
            self.invoice.invoice_number if self.invoice_id and self.invoice
            else self.credit_note.credit_note_number if self.credit_note_id and self.credit_note
            else self.debit_note.debit_note_number if self.debit_note_id and self.debit_note
            else str(self.id)
        )
        return f"E-Invoice IRN: {self.irn or 'Pending'} for {ref}"


from django.db.models.signals import pre_delete
from django.dispatch import receiver

@receiver(pre_delete, sender=SalesOrder)
def revert_quotation_on_sales_order_delete(sender, instance, **kwargs):
    if getattr(instance, 'source_quotation', None):
        try:
            q = instance.source_quotation
            other_orders = sender.objects.filter(source_quotation=q).exclude(pk=instance.pk).exists()
            if not other_orders:
                has_pending = q.items.filter(approval_status='pending').exists()
                q.status = 'pending' if has_pending else 'approved'
                q.save(update_fields=['status'])
                q.items.update(converted_to_order=False)
        except Exception:
            pass

