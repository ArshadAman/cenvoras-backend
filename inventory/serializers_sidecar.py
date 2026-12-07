from billing.uqc import UQCQuantityMixin
from billing.uqc import to_qty
from django.db import transaction
from rest_framework import serializers
from cenvoras.serializer_fields import TenantScopedPrimaryKeyRelatedField, TenantScopedSerializerMixin
from .models import Product, ProductBatch, Warehouse
from .models_sidecar import ProductMeta, BillOfMaterial, StockJournal, StockJournalItem
from .stock_sync import apply_stock_delta

class ProductMetaSerializer(serializers.ModelSerializer):
    secondary_stock = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)
    bag_weight = serializers.DecimalField(max_digits=10, decimal_places=3, required=False, allow_null=True)
    tare_weight = serializers.DecimalField(max_digits=10, decimal_places=3, required=False, allow_null=True)
    mandi_tax = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)
    labour_charge = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)
    is_h1 = serializers.BooleanField(required=False, allow_null=True)
    is_narcotic = serializers.BooleanField(required=False, allow_null=True)
    is_new_launch = serializers.BooleanField(required=False, allow_null=True)
    expiry_date = serializers.DateField(required=False, allow_null=True)
    temperature = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    storage_condition = serializers.CharField(required=False, allow_null=True, allow_blank=True)

    def validate_barcode(self, value):
        if value == '':
            return None
        if value:
            from cenvoras.serializer_fields import resolve_serializer_tenant
            tenant = resolve_serializer_tenant(self.context)
            if tenant is not None:
                qs = ProductMeta.objects.filter(created_by=tenant, barcode=value)
                if self.instance and self.instance.pk:
                    qs = qs.exclude(pk=self.instance.pk)
                elif self.parent and getattr(self.parent, 'instance', None):
                    qs = qs.exclude(product=self.parent.instance)
                if qs.exists():
                    raise serializers.ValidationError('A product with this barcode already exists in your inventory.')
        return value

    class Meta:
        model = ProductMeta
        fields = [
            'barcode', 'expiry_date', 'secondary_stock', 'tags', 'is_h1', 'is_narcotic', 
            'bag_weight', 'tare_weight', 'mandi_tax', 'labour_charge', 
            'is_new_launch', 'salt_composition', 'bundle_items',
            'temperature', 'storage_condition'
        ]

class BillOfMaterialSerializer(serializers.ModelSerializer):
    finished_good = TenantScopedPrimaryKeyRelatedField(
        queryset=Product.objects.all(),
        tenant_field='created_by',
        required=False,
        allow_null=True,
    )
    finished_good_display = serializers.SerializerMethodField()
    
    class Meta:
        model = BillOfMaterial
        fields = [
            'id', 'finished_good', 'finished_good_name', 'finished_good_display',
            'name', 'is_active', 'components', 'production_time', 
            'batch_size', 'testing_notes', 'created_by', 'created_at'
        ]
        read_only_fields = ['id', 'created_by', 'created_at']

    def get_finished_good_display(self, obj):
        if obj.finished_good:
            return obj.finished_good.name
        return obj.finished_good_name

class StockJournalItemSerializer(TenantScopedSerializerMixin, UQCQuantityMixin, serializers.ModelSerializer):
    tenant_field_map = {'product': 'created_by', 'batch': 'product__created_by'}
    product_name = serializers.CharField(source='product.name', read_only=True)
    batch_number = serializers.CharField(source='batch.batch_number', read_only=True, allow_null=True)
    batch = TenantScopedPrimaryKeyRelatedField(
        queryset=ProductBatch.objects.all(),
        tenant_field='product__created_by',
        required=False,
        allow_null=True,
    )

    def validate(self, attrs):
        product = attrs.get('product')
        batch = attrs.get('batch')
        if batch and product and batch.product_id != product.id:
            raise serializers.ValidationError({'batch': 'Batch does not belong to the selected product.'})
        return attrs

    class Meta:
        model = StockJournalItem
        fields = ['id', 'product', 'product_name', 'batch', 'batch_number', 'quantity']

class StockJournalSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    items = StockJournalItemSerializer(many=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    created_by = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = StockJournal
        fields = [
            'id', 'date', 'voucher_no', 'warehouse', 'warehouse_name',
            'adjustment_type', 'notes', 'items', 'created_by', 'created_at'
        ]
        read_only_fields = ['id', 'created_at', 'created_by']

    def create(self, validated_data):
        items_data = validated_data.pop('items')
        request = self.context.get('request')
        tenant = getattr(request.user, 'active_tenant', request.user) if request else None
        if not tenant:
            raise serializers.ValidationError('Authentication required.')
        validated_data['created_by'] = tenant

        warehouse = validated_data.get('warehouse')
        if not warehouse:
            raise serializers.ValidationError({'warehouse': 'Warehouse is required.'})

        with transaction.atomic():
            journal = StockJournal.objects.create(**validated_data)

            for item_data in items_data:
                product = item_data['product']
                if product.created_by_id != tenant.id:
                    raise serializers.ValidationError({'product': f'Product "{product.name}" not found.'})

                qty_delta = to_qty(item_data.get('quantity') or 0)
                if qty_delta == 0:
                    raise serializers.ValidationError({'quantity': 'Quantity cannot be zero.'})

                # Lock product row then apply StockPoint + Product.stock sync
                product = Product.objects.select_for_update().get(pk=product.pk)
                batch_in = item_data.get('batch')
                _sp, batch, _new_qty = apply_stock_delta(
                    product,
                    warehouse,
                    qty_delta,
                    batch=batch_in,
                )
                StockJournalItem.objects.create(
                    journal=journal,
                    product=product,
                    batch=batch,
                    quantity=qty_delta,
                )

        return journal
