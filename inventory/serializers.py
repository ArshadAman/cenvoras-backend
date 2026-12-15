from billing.uqc import QuantityAsNumberMixin, UQCQuantityMixin
from billing.uqc import to_qty
import re
from rest_framework import serializers
from cenvoras.serializer_fields import TenantScopedPrimaryKeyRelatedField, TenantScopedSerializerMixin
from .models import Product, Warehouse, StockPoint, StockTransfer, StockTransferItem, ProductBatch, ProductMeta, BillOfMaterial, StockJournal, StockJournalItem
from .models_sidecar import ProductMeta, BillOfMaterial, StockJournal
from .serializers_sidecar import ProductMetaSerializer, BillOfMaterialSerializer, StockJournalSerializer

class ProductSerializer(QuantityAsNumberMixin, serializers.ModelSerializer):
    unit = serializers.CharField(max_length=50, required=False, allow_blank=True, default='pcs')
    cost_price = serializers.DecimalField(source='price', max_digits=14, decimal_places=4, required=False, allow_null=True)
    sale_price = serializers.DecimalField(max_digits=14, decimal_places=4, required=False)
    current_stock = serializers.DecimalField(source='stock', max_digits=15, decimal_places=3, read_only=True)
    meta = ProductMetaSerializer(required=False)
    
    class Meta:
        model = Product
        fields = [
            'id', 'item_code', 'name', 'hsn_sac_code', 'description', 'manufacturer', 'internal_reference', 'tax', 'stock', 'current_stock', 'unit',
            'secondary_unit', 'conversion_factor',
            'cost_price', 'price', 'sale_price', 'warranty_months', 'low_stock_alert', 'is_active', 'created_by',
            'created_at', 'updated_at', 'meta'
        ]
        read_only_fields = ['id', 'created_by', 'current_stock', 'created_at', 'updated_at']

    def validate(self, attrs):
        # Stock can only be set on create. On edit, stock is managed via
        # Purchase Bills, Sales Invoices, and Stock Adjustments.
        if self.instance is not None:
            # Preserve existing stock — don't allow direct stock overwrite via Product form
            attrs.pop('stock', None)
        else:
            stock = attrs.get('stock')
            if stock is not None and stock < 0:
                raise serializers.ValidationError({'stock': 'Initial stock cannot be negative.'})

        sale_price = attrs.get('sale_price')
        if sale_price is None and self.instance is not None:
            sale_price = self.instance.sale_price

        if sale_price in (None, ''):
            raise serializers.ValidationError({'sale_price': 'Sale price is required.'})

        # Validate HSN/SAC via shared helper (same messages as invoice/purchase)
        hsn_sac = attrs.get('hsn_sac_code')
        if hsn_sac is None and self.instance is not None:
            hsn_sac = self.instance.hsn_sac_code
        request = self.context.get('request')
        user = request.user if request else None
        tenant = getattr(user, 'active_tenant', user) if user else None
        from billing.gst_utils import validate_hsn_sac_code
        try:
            attrs['hsn_sac_code'] = validate_hsn_sac_code(hsn_sac, tenant)
        except ValueError as e:
            raise serializers.ValidationError({'hsn_sac_code': str(e)})

        cost_price = attrs.get('price')
        if cost_price is None:
            attrs['price'] = self.instance.price if self.instance else 0

        # Validate item_code uniqueness within tenant
        item_code = attrs.get('item_code')
        if item_code:
            item_code = str(item_code).strip()
            attrs['item_code'] = item_code
            request = self.context.get('request')
            user = request.user if request else None
            tenant = getattr(user, 'active_tenant', user) if user else None
            if tenant:
                qs = Product.objects.filter(created_by=tenant, item_code__iexact=item_code)
                if self.instance:
                    qs = qs.exclude(id=self.instance.id)
                if qs.exists():
                    raise serializers.ValidationError({'item_code': f"Item code '{item_code}' is already used by another product."})

        internal_ref = attrs.get('internal_reference')
        if internal_ref:
            attrs['internal_reference'] = str(internal_ref).strip()

        return attrs

    def create(self, validated_data):
        meta_data = validated_data.pop('meta', None)
        # Explicitly set created_by from context if not present (usually validation handles this but good to be safe)
        if 'created_by' not in validated_data:
             req_user = self.context['request'].user
             validated_data['created_by'] = getattr(req_user, 'active_tenant', req_user)

        product = Product.objects.create(**validated_data)
        
        if meta_data:
            ProductMeta.objects.create(product=product, **meta_data)
        else:
            # Create empty meta to ensure 1-to-1 existence
            ProductMeta.objects.create(product=product)
            
        return product

    def update(self, instance, validated_data):
        meta_data = validated_data.pop('meta', None)
        
        # Update product fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        
        # Update meta fields
        if meta_data:
            meta, created = ProductMeta.objects.get_or_create(product=instance)
            for attr, value in meta_data.items():
                setattr(meta, attr, value)
            meta.save()
            
        return instance

class WarehouseSerializer(serializers.ModelSerializer):
    total_quantity = serializers.SerializerMethodField()

    class Meta:
        model = Warehouse
        fields = [
            'id', 'name', 'code', 'address', 'state', 'contact_person',
            'phone', 'email', 'warehouse_type', 'gstin',
            'dl_number_20b', 'dl_number_21b', 'dl_expiry_date',
            'is_active', 'archived_at', 'archive_reason', 'total_quantity', 'created_by', 'created_at',
        ]
        read_only_fields = ['id', 'archived_at', 'total_quantity', 'created_by', 'created_at']

    def get_total_quantity(self, obj):
        annotated = getattr(obj, 'total_quantity', None)
        if annotated is not None:
            return float(annotated)
        from django.db.models import Sum
        return float(obj.stock_points.aggregate(t=Sum('quantity'))['t'] or 0)

    def validate(self, attrs):
        request = self.context.get('request')
        user = request.user if request else None
        tenant = getattr(user, 'active_tenant', user) if user else None

        code = attrs.get('code')
        if code is not None:
            code = str(code).strip().upper()
            attrs['code'] = code
            if code and tenant:
                qs = Warehouse.objects.filter(created_by=tenant, code__iexact=code)
                if self.instance:
                    qs = qs.exclude(pk=self.instance.pk)
                if qs.exists():
                    raise serializers.ValidationError({'code': f"Warehouse code '{code}' already exists."})

        gstin = attrs.get('gstin')
        if gstin is not None:
            gstin = str(gstin).strip().upper()
            attrs['gstin'] = gstin
            if gstin:
                from billing.gst_utils import CODE_TO_STATE_NAME, get_state_code_from_gstin
                if len(gstin) != 15 or not re.match(r'^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$', gstin):
                    raise serializers.ValidationError({'gstin': 'Enter a valid 15-character GSTIN.'})
                gst_state_code = get_state_code_from_gstin(gstin)
                if gst_state_code not in CODE_TO_STATE_NAME:
                    raise serializers.ValidationError({'gstin': 'GSTIN has an invalid state code.'})
                if not attrs.get('state') and not (self.instance and self.instance.state):
                    attrs['state'] = CODE_TO_STATE_NAME[gst_state_code]
        return attrs

class ProductBatchSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    total_stock = serializers.SerializerMethodField()
    parent_batch_number = serializers.CharField(source='parent_batch.batch_number', read_only=True, default=None)
    require_batch_dates = serializers.SerializerMethodField()
    track_batches = serializers.SerializerMethodField()
    available_quantity = serializers.SerializerMethodField()
    stock_points = serializers.SerializerMethodField()
    
    class Meta:
        model = ProductBatch
        fields = [
            'id', 'product', 'product_name', 'batch_number', 'expiry_date', 
            'manufacturing_date', 'mrp', 'cost_price', 'sale_price', 
            'is_active', 'notes', 'total_stock', 'parent_batch', 'parent_batch_number',
            'quality_status', 'split_reason', 'require_batch_dates',
            'track_batches', 'available_quantity', 'stock_points',
        ]

    def get_require_batch_dates(self, obj):
        meta = getattr(obj.product, 'meta', None)
        return bool(getattr(meta, 'require_batch_dates', False))

    def get_track_batches(self, obj):
        meta = getattr(obj.product, 'meta', None)
        return bool(getattr(meta, 'track_batches', False))

    def get_available_quantity(self, obj):
        total = sum(float(sp.quantity or 0) for sp in obj.stock_points.all())
        return round(total, 3)

    def get_stock_points(self, obj):
        return [
            {
                'id': str(sp.id),
                'warehouse': str(sp.warehouse_id),
                'warehouse_name': sp.warehouse.name if sp.warehouse_id else '',
                'quantity': float(sp.quantity or 0),
            }
            for sp in obj.stock_points.all()
            if (sp.quantity or 0) != 0
        ]

    def get_total_stock(self, obj):
        annotated = getattr(obj, 'total_stock', None)
        if annotated is not None:
            return float(annotated)
        from django.db.models import Sum
        return float(obj.stock_points.aggregate(total=Sum('quantity'))['total'] or 0)

class StockPointSerializer(QuantityAsNumberMixin, serializers.ModelSerializer):
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    batch_number = serializers.CharField(source='batch.batch_number', read_only=True)
    expiry_date = serializers.DateField(source='batch.expiry_date', read_only=True)
    quality_status = serializers.CharField(source='batch.quality_status', read_only=True)
    product_name = serializers.CharField(source='batch.product.name', read_only=True)
    product_id = serializers.PrimaryKeyRelatedField(source='batch.product', read_only=True)
    
    class Meta:
        model = StockPoint
        fields = [
            'id', 'warehouse', 'warehouse_name', 'batch', 'batch_number', 
            'expiry_date', 'quality_status', 'quantity', 'product_name', 'product_id',
            'last_updated',
        ]

class StockTransferItemSerializer(TenantScopedSerializerMixin, UQCQuantityMixin, serializers.ModelSerializer):
    tenant_field_map = {'product': 'created_by', 'batch': 'product__created_by'}
    product_name = serializers.CharField(source='product.name', read_only=True)
    batch_number = serializers.CharField(source='batch.batch_number', read_only=True)

    def validate(self, attrs):
        product = attrs.get('product')
        batch = attrs.get('batch')
        if batch and product and batch.product_id != product.id:
            raise serializers.ValidationError({'batch': 'Batch does not belong to the selected product.'})
        return attrs

    class Meta:
        model = StockTransferItem
        fields = ['id', 'product', 'product_name', 'batch', 'batch_number', 'quantity', 'rate', 'value']
        read_only_fields = ['rate', 'value']
        extra_kwargs = {'batch': {'required': False}}

class StockTransferSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    """UAT P1 #15: same-GSTIN transfer = delivery challan at WAC, no GST, capped at stock on hand."""
    items = StockTransferItemSerializer(many=True)
    source_warehouse_name = serializers.CharField(source='source_warehouse.name', read_only=True)
    destination_warehouse_name = serializers.CharField(source='destination_warehouse.name', read_only=True)
    created_by = serializers.PrimaryKeyRelatedField(read_only=True)
    warnings = serializers.SerializerMethodField()
    transfer_date = serializers.DateField(required=False)
    can_reverse = serializers.SerializerMethodField()

    class Meta:
        model = StockTransfer
        fields = [
            'id', 'source_warehouse', 'source_warehouse_name', 
            'destination_warehouse', 'destination_warehouse_name',
            'transfer_date', 'status', 'notes', 'reason', 'reference_no',
            'transfer_classification', 'idempotency_key',
            'reversed_at', 'reversal_reason', 'can_reverse',
            'items', 'created_by',
            'challan_number', 'total_value', 'warnings',
        ]
        read_only_fields = [
            'id', 'created_by', 'challan_number', 'total_value',
            'transfer_classification', 'reversed_at', 'reversal_reason', 'can_reverse',
        ]

    def get_can_reverse(self, obj):
        return obj.status == 'completed'

    def get_warnings(self, obj):
        from .transfer_service import transfer_warnings
        return transfer_warnings(obj.total_value or 0)

    def validate(self, attrs):
        request = self.context.get('request')
        if request and getattr(request, 'user', None) and not self.instance:
            src = attrs.get('source_warehouse')
            if src:
                from users.warehouse_access import user_can_access_warehouse
                src_id = src.id if hasattr(src, 'id') else src
                if not user_can_access_warehouse(request.user, src_id):
                    raise serializers.ValidationError({
                        'source_warehouse': 'You are not authorized to transfer stock out of this warehouse/store.'
                    })
        return attrs

    def update(self, instance, validated_data):
        # Stock and the journal are posted once at creation; editing lines/locations would desync them.
        validated_data.pop('items', None)
        for f in ('source_warehouse', 'destination_warehouse', 'transfer_date', 'idempotency_key'):
            validated_data.pop(f, None)
        return super().update(instance, validated_data)

    def create(self, validated_data):
        from django.db import transaction
        from .models import StockPoint
        from .stock_sync import reconcile_product_stock, resolve_batch_for_product
        from .transfer_service import (
            TransferError, classify_transfer, next_challan_number, post_transfer_journal, validate_transfer,
        )

        items_data = validated_data.pop('items')
        request = self.context['request']
        tenant = getattr(request.user, 'active_tenant', request.user)
        idem_key = (validated_data.get('idempotency_key') or '').strip()
        if idem_key:
            existing = StockTransfer.objects.filter(created_by=tenant, idempotency_key=idem_key).first()
            if existing is not None:
                return existing

        validated_data['created_by'] = tenant
        # Create as pending first so post_save signal does not move stock before items exist
        target_status = validated_data.get('status') or 'completed'
        validated_data['status'] = 'pending'

        with transaction.atomic():
            lines = []
            for item_data in items_data:
                product = item_data['product']
                batch = item_data.get('batch')
                meta = getattr(product, 'meta', None)
                if batch is None:
                    if getattr(meta, 'track_batches', False):
                        raise serializers.ValidationError({
                            'items': [f'{product.name}: explicit batch selection is required for batch-tracked products.']
                        })
                    batch = resolve_batch_for_product(product)
                lines.append((product, batch, item_data['quantity']))
            try:
                src = validated_data.get('source_warehouse')
                dst = validated_data.get('destination_warehouse')
                total_value, valued = validate_transfer(tenant, src, dst, lines)
                classification = classify_transfer(tenant, src, dst)
            except TransferError as exc:
                raise serializers.ValidationError({'items': exc.errors})

            validated_data['transfer_classification'] = classification
            validated_data['challan_number'] = next_challan_number(tenant, on_date=validated_data.get('transfer_date'))
            validated_data['total_value'] = total_value
            transfer = StockTransfer.objects.create(**validated_data)

            for v in valued:
                StockTransferItem.objects.create(
                    transfer=transfer, product=v['product'], batch=v['batch'],
                    quantity=v['qty'], rate=v['rate'], value=v['value'],
                )

            if target_status == 'completed':
                for item in transfer.items.select_related('product', 'batch').all():
                    source_stock, _ = StockPoint.objects.select_for_update().get_or_create(
                        warehouse=transfer.source_warehouse,
                        batch=item.batch,
                        defaults={'quantity': 0},
                    )
                    if to_qty(source_stock.quantity or 0) < to_qty(item.quantity):
                        raise serializers.ValidationError({'items': [
                            f"{item.product.name}: only {source_stock.quantity} in stock at "
                            f"{transfer.source_warehouse.name}."]})
                    source_stock.quantity = to_qty(source_stock.quantity or 0) - to_qty(item.quantity)
                    source_stock.save(update_fields=['quantity', 'last_updated'])

                    dest_stock, _ = StockPoint.objects.select_for_update().get_or_create(
                        warehouse=transfer.destination_warehouse,
                        batch=item.batch,
                        defaults={'quantity': 0},
                    )
                    dest_stock.quantity = to_qty(dest_stock.quantity or 0) + to_qty(item.quantity)
                    dest_stock.save(update_fields=['quantity', 'last_updated'])
                    reconcile_product_stock(item.product, save=True)

                transfer._stock_applied_inline = True
                transfer.status = 'completed'
                transfer.save(update_fields=['status'])
                post_transfer_journal(transfer, tenant, entered_by=request.user)

            try:
                from audit_log.models import AuditLog
                AuditLog.objects.create(
                    tenant=tenant,
                    user=request.user,
                    user_email=getattr(request.user, 'email', '') or '',
                    action='CREATE',
                    model_name='StockTransfer',
                    object_id=str(transfer.id),
                    object_repr=f"{transfer.challan_number} ({src.name} -> {dst.name})",
                    changes={
                        'challan_number': transfer.challan_number,
                        'classification': classification,
                        'reason': transfer.reason,
                        'reference_no': transfer.reference_no,
                        'total_value': str(total_value),
                    },
                )
            except Exception:
                pass

        return transfer


# ── Price Lists & Schemes ──────────────────────────────────────

from .models_pricing import PriceList, PriceListItem, Scheme

class PriceListItemSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)

    class Meta:
        model = PriceListItem
        fields = ['id', 'product', 'product_name', 'price', 'min_qty']


class PriceListSerializer(serializers.ModelSerializer):
    items = PriceListItemSerializer(many=True, required=False)

    class Meta:
        model = PriceList
        fields = ['id', 'name', 'currency', 'party_category', 'is_active', 'created_by', 'created_at', 'items']
        read_only_fields = ['id', 'created_by', 'created_at']

    def create(self, validated_data):
        items_data = validated_data.pop('items', [])
        req_user = self.context['request'].user
        validated_data['created_by'] = getattr(req_user, 'active_tenant', req_user)
        price_list = PriceList.objects.create(**validated_data)
        for item_data in items_data:
            PriceListItem.objects.create(price_list=price_list, **item_data)
        return price_list

    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        if items_data is not None:
            instance.items.all().delete()
            for item_data in items_data:
                PriceListItem.objects.create(price_list=instance, **item_data)
        return instance


class SchemeSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    free_product_name = serializers.CharField(source='free_product.name', read_only=True, default=None)

    class Meta:
        model = Scheme
        fields = [
            'id', 'name', 'scheme_type',
            'start_date', 'end_date', 'is_active',
            'product', 'product_name', 'min_qty',
            'free_product', 'free_product_name', 'free_qty',
            'discount_amount', 'discount_percent',
            'created_by',
        ]
        read_only_fields = ['id', 'created_by']

    def create(self, validated_data):
        user = self.context['request'].user
        validated_data['created_by'] = getattr(user, 'active_tenant', user)
        return super().create(validated_data)