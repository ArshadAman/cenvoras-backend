from billing.uqc import UQCQuantityMixin
from datetime import date
from decimal import Decimal
from uuid import UUID

from rest_framework import serializers
from cenvoras.serializer_fields import TenantScopedSerializerMixin
from rest_framework.exceptions import APIException
from subscription.services import can_auto_create_inventory_product
from .models_sidecar import (
    TransactionMeta,
    SalesOrder,
    SalesOrderItem,
    DeliveryChallan,
    DeliveryChallanItem,
    PurchaseIndent,
    PurchaseIndentItem,
    InvoiceSettings,
    Quotation,
    QuotationItem,
    PartyMeta,
)
from inventory.models import Product, Warehouse, ProductBatch, StockPoint
from billing.models import Customer
from django.db.models import F, Q


def _raise_number_conflict(exc):
    error = APIException({'error': str(exc), 'details': str(exc)})
    error.status_code = 409
    raise error


def resolve_or_create_customer(user, customer_name, customer_email=None, customer_phone=None,
                               customer_address=None, customer_gstin=None, place_of_supply=None):
    """
    Resolves an existing Customer by GSTIN -> Email -> Name (for this tenant),
    updating any newly provided contact/address fields.
    If not found, creates a new Customer globally and ensures PartyMeta exists.
    """
    from billing.models import Customer
    from billing.models_sidecar import PartyMeta
    from billing.serializers import normalize_indian_state_choice

    customer_name = (customer_name or '').strip()
    customer_email = (customer_email or '').strip()
    customer_phone = (customer_phone or '').strip()
    customer_address = (customer_address or '').strip()
    customer_gstin = (customer_gstin or '').strip().upper()

    if not customer_name and not customer_gstin:
        return None

    customer = None
    # 1. Match by GSTIN first if provided
    if customer_gstin:
        customer = Customer.objects.filter(gstin__iexact=customer_gstin, created_by=user).first()

    # 2. Match by email second if provided
    if not customer and customer_email:
        customer = Customer.objects.filter(email__iexact=customer_email, created_by=user).first()

    # 3. Match by name third
    if not customer and customer_name:
        customer = Customer.objects.filter(name__iexact=customer_name, created_by=user).first()

    if customer:
        update_fields = []
        if customer_name and customer.name != customer_name:
            customer.name = customer_name
            update_fields.append('name')
        if customer_address and not customer.address:
            customer.address = customer_address
            update_fields.append('address')
        if customer_gstin and not customer.gstin:
            customer.gstin = customer_gstin
            update_fields.append('gstin')
        if customer_phone and not customer.phone:
            customer.phone = customer_phone
            update_fields.append('phone')
        if customer_email and not customer.email:
            customer.email = customer_email
            update_fields.append('email')
        if not customer.state:
            st = None
            if customer_gstin and len(customer_gstin) >= 2:
                st = normalize_indian_state_choice(customer_gstin[:2])
            elif place_of_supply:
                st = normalize_indian_state_choice(place_of_supply)
            if st:
                customer.state = st
                update_fields.append('state')
        if update_fields:
            customer.save(update_fields=update_fields)
        PartyMeta.objects.get_or_create(customer=customer)
        return customer

    # Not found -> Create global Customer record
    derived_state = None
    if customer_gstin and len(customer_gstin) >= 2:
        derived_state = normalize_indian_state_choice(customer_gstin[:2])
    elif place_of_supply:
        derived_state = normalize_indian_state_choice(place_of_supply)

    customer = Customer.objects.create(
        name=customer_name or customer_gstin,
        email=customer_email or None,
        phone=customer_phone or None,
        address=customer_address or None,
        gstin=customer_gstin or None,
        state=derived_state,
        created_by=user,
    )
    PartyMeta.objects.get_or_create(customer=customer)
    return customer



def _legacy_customer_gstins(serializer):
    """GSTINs already on record for this document/customer (accepted on format alone, item 14)."""
    from billing.models import Customer
    legacy = [getattr(serializer.instance, 'customer_gstin', None)]
    cid = (getattr(serializer, 'initial_data', None) or {}).get('customer')
    if cid:
        try:
            tenant = getattr(request.user, 'active_tenant', request.user) if request and getattr(request, 'user', None) else None
            c_qs = Customer.objects.filter(pk=cid, created_by=tenant) if tenant else Customer.objects.filter(pk=cid)
            legacy += list(c_qs.values_list('gstin', flat=True)[:1])
        except Exception:
            pass
    return legacy

class TransactionMetaSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = TransactionMeta
        fields = ['status', 'delivery_status', 'delivery_boy', 'tags', 'bank_account_id', 'template_id', 'linked_challans']

class PartyMetaSerializer(serializers.ModelSerializer):
    class Meta:
        model = PartyMeta
        fields = ['loyalty_points', 'party_category', 'credit_days', 'gst_type', 'whatsapp_number', 'preview_templates', 'shipping_addresses']

class InvoiceSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = InvoiceSettings
        fields = [
            'print_offset_x',
            'print_offset_y',
            'template_name',
            'terms_conditions',
            'header_text',
            'footer_text',
            'show_item_description',
            'show_item_hsn',
            'show_item_batch',
            'require_item_batch',
            'show_item_free_quantity',
            'show_item_discount',
            'show_item_tax',
            'show_item_manufacturer',
            'show_item_storage_condition',
            'show_item_internal_reference',
            'show_item_purchase_price',
            'show_cenvora_footer',
            'allow_cenvora_footer_toggle',
        ]
        read_only_fields = []

    def update(self, instance, validated_data):
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        is_staff = bool(user and (getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False)))

        if 'allow_cenvora_footer_toggle' in validated_data and not is_staff:
            validated_data.pop('allow_cenvora_footer_toggle', None)

        if 'show_cenvora_footer' in validated_data and not is_staff:
            if not instance.allow_cenvora_footer_toggle:
                validated_data.pop('show_cenvora_footer', None)

        return super().update(instance, validated_data)

class SalesOrderItemSerializer(UQCQuantityMixin, serializers.ModelSerializer):
    id = serializers.IntegerField(required=False, allow_null=True)
    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all(), required=False, allow_null=True)
    row_type = serializers.CharField(required=False, default='item')
    sort_order = serializers.IntegerField(required=False, default=0, min_value=0)
    product_name = serializers.CharField(source='product.name', read_only=True)
    unit = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    hsn_sac_code = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    discount = serializers.DecimalField(required=False, default=0, max_digits=8, decimal_places=2)
    tax = serializers.DecimalField(required=False, default=0, max_digits=8, decimal_places=2)
    free_quantity = serializers.DecimalField(max_digits=15, decimal_places=3, min_value=0, required=False, default=0)
    dispatched_quantity = serializers.DecimalField(max_digits=15, decimal_places=3, read_only=True)
    pending_quantity = serializers.DecimalField(max_digits=15, decimal_places=3, read_only=True)
    fulfillment_status = serializers.SerializerMethodField(read_only=True)
    description = serializers.CharField(required=False, allow_blank=True, default='')
    source_item_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    
    class Meta:
        model = SalesOrderItem
        fields = [
            'id', 'sort_order', 'row_type', 'product', 'product_name', 'description', 'hsn_sac_code', 'quantity',
            'dispatched_quantity', 'pending_quantity', 'fulfillment_status', 'free_quantity', 'unit',
            'price', 'discount', 'tax', 'amount', 'source_item_id'
        ]

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['row_type'] = getattr(instance, 'row_type', 'item') or 'item'
        ret['product_name'] = instance.product.name if instance.product else (instance.description or 'Note')
        ret['product_description'] = instance.description or ((instance.product.description if instance.product else '') or '')
        ret['hsn_sac_code'] = (
            getattr(instance, 'hsn_sac_code', None)
            or (getattr(instance.product, 'hsn_sac_code', None) if instance.product else None)
            or ''
        )
        return ret

    def get_fulfillment_status(self, obj):
        dispatched = obj.dispatched_quantity or 0
        total = obj.quantity or 0
        if dispatched == 0:
            return 'pending'
        elif dispatched < total:
            return 'partial'
        return 'fulfilled'

    def to_internal_value(self, data):
        # Allow passing product name instead of UUID
        if hasattr(data, 'copy'):
            data = data.copy()
        else:
            data = dict(data)
        if 'product_description' in data and not data.get('description'):
            data['description'] = data.get('product_description') or ''

        row_type = data.get('row_type', 'item')
        product_value = data.get('product')
        if row_type == 'note' or (not product_value and data.get('description')):
            data['row_type'] = 'note'
            data['product'] = None
            data['quantity'] = 0
            data['free_quantity'] = 0
            data['price'] = 0
            data['discount'] = 0
            data['tax'] = 0
            data['amount'] = 0
            data['unit'] = ''
            return super().to_internal_value(data)

        if not product_value:
            raise serializers.ValidationError({'product': 'Product is required.'})

        user = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
        product_obj = None

        try:
            # Try UUID first
            product_uuid = UUID(str(product_value))
            product_obj = Product.objects.filter(id=product_uuid, created_by=user).first()
            if product_obj and (data.get('sync_to_inventory') or data.get('update_inventory')):
                product_name_input = data.get('product_name') or data.get('name')
                if product_name_input and str(product_name_input).strip() and product_obj.name != str(product_name_input).strip():
                    product_obj.name = str(product_name_input).strip()
                    product_obj.save(update_fields=['name'])
        except (ValueError, TypeError):
            # Try name
            product_obj = Product.objects.filter(name__iexact=str(product_value).strip(), created_by=user).first()
            
            if not product_obj:
                can_auto_create = can_auto_create_inventory_product(user)
                confirm_create = data.get('confirm_create_product') in (True, 'true', 'True', '1', 1)
                if can_auto_create and confirm_create:
                    product_obj = Product.objects.create(
                        name=str(product_value).strip(),
                        hsn_sac_code=data.get('hsn_sac_code') or '',
                        price=data.get('price', 0),
                        unit=data.get('unit') or 'pcs',
                        created_by=user
                    )
                elif can_auto_create:
                    raise serializers.ValidationError({
                        'product': (
                            f'Product "{product_value}" was not found. '
                            'Confirm catalog create (confirm_create_product=true) or pass a product UUID.'
                        )
                    })
                else:
                    raise serializers.ValidationError({'product': f'Product "{product_value}" not found in inventory.'})

        data['product'] = product_obj.id
        if not data.get('unit') and product_obj and product_obj.unit:
            data['unit'] = product_obj.unit
        if not data.get('hsn_sac_code') and product_obj and getattr(product_obj, 'hsn_sac_code', None):
            data['hsn_sac_code'] = product_obj.hsn_sac_code
        return super().to_internal_value(data)

class SalesOrderSerializer(serializers.ModelSerializer):
    items = SalesOrderItemSerializer(many=True)
    customer_name = serializers.CharField(required=False, allow_blank=True)
    customer_display_name = serializers.CharField(source='customer.name', read_only=True)
    customer_email = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True)
    customer_phone = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True)
    customer_address = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    customer_gstin = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    created_by = serializers.PrimaryKeyRelatedField(read_only=True)

    order_number = serializers.CharField(required=False, allow_blank=True)
    date = serializers.DateField(required=False, allow_null=True)
    invoice_number = serializers.CharField(write_only=True, required=False, allow_blank=True)
    invoice_date = serializers.DateField(write_only=True, required=False, allow_null=True)

    class Meta:
        model = SalesOrder
        fields = [
            'id', 'order_number', 'date', 'customer', 'customer_name', 'customer_display_name',
            'customer_email', 'customer_phone', 'customer_address', 'customer_gstin', 'due_date',
            'delivery_address', 'place_of_supply', 'round_off', 'stage', 'total_amount', 'notes',
            'po_number', 'po_date', 'source_quotation', 'bank_account_id', 'template_id', 'additional_charges', 'items',
            'created_by', 'created_at', 'invoice_number', 'invoice_date'
        ]
        read_only_fields = ['id', 'created_at', 'created_by', 'customer']

    def to_internal_value(self, data):
        if hasattr(data, 'copy'):
            data = data.copy()
        else:
            data = dict(data)
        if not data.get('order_number') and data.get('invoice_number'):
            data['order_number'] = data.get('invoice_number')
        if not data.get('date') and data.get('invoice_date'):
            data['date'] = data.get('invoice_date')
        if 'total_amount' in data and data['total_amount'] is not None and str(data['total_amount']).strip():
            try:
                data['total_amount'] = f"{Decimal(str(data['total_amount'])).quantize(Decimal('0.01')):.2f}"
            except Exception:
                pass
        if 'round_off' in data and data['round_off'] is not None and str(data['round_off']).strip():
            try:
                data['round_off'] = f"{Decimal(str(data['round_off'])).quantize(Decimal('0.01')):.2f}"
            except Exception:
                pass
        return super().to_internal_value(data)

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        from billing.sequence_service import display_document_number
        from billing.models_sidecar import DeliveryChallan
        from billing.models import SalesInvoice
        ret['display_number'] = display_document_number(instance.order_number)
        ret['customer_name'] = instance.customer_name or (instance.customer.name if instance.customer else '')
        ret['customer_gstin'] = (
            instance.customer_gstin
            or (instance.customer.gstin if instance.customer else None)
            or ''
        )
        ret['invoice_number'] = instance.order_number
        ret['invoice_date'] = str(instance.date) if instance.date else ''
        ret['delivery_address'] = instance.delivery_address or ''
        ret['place_of_supply'] = instance.place_of_supply or ''
        ret['due_date'] = str(instance.due_date) if instance.due_date else None
        ret['round_off'] = str(instance.round_off or 0)

        # Linked challans info
        linked_challans = list(DeliveryChallan.objects.filter(sales_order=instance).values_list('challan_number', flat=True))
        # Linked invoices info
        linked_invoices = list(SalesInvoice.objects.filter(
            Q(source_sales_order=instance) | Q(po_number=instance.order_number, created_by=instance.created_by)
        ).values_list('invoice_number', flat=True))

        ret['has_challans'] = len(linked_challans) > 0
        ret['challan_numbers'] = linked_challans
        ret['challan_number'] = ", ".join(linked_challans) if linked_challans else None
        ret['has_invoices'] = len(linked_invoices) > 0
        ret['is_invoiced'] = len(linked_invoices) > 0
        ret['invoice_numbers'] = linked_invoices
        return ret

    def validate(self, attrs):
        customer_name = (attrs.get('customer_name') or '').strip()
        customer_gstin = (attrs.get('customer_gstin') or '').strip()
        if not customer_name and not customer_gstin and not attrs.get('customer') and not (self.instance and (getattr(self.instance, 'customer_id', None) or getattr(self.instance, 'customer_name', None))):
            raise serializers.ValidationError({
                'customer_name': 'Please enter or select a customer.'
            })
        return attrs

    def _resolve_customer(self, validated_data):
        """Resolves existing Customer (GSTIN -> Email -> Name) or creates a global record."""
        customer_name = validated_data.get('customer_name')
        customer_email = validated_data.pop('customer_email', None) or ''
        customer_phone = validated_data.pop('customer_phone', None) or ''
        customer_address = validated_data.get('customer_address') or ''
        customer_gstin = validated_data.get('customer_gstin') or ''
        place_of_supply = validated_data.get('place_of_supply')
        user = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)

        return resolve_or_create_customer(
            user=user,
            customer_name=customer_name,
            customer_email=customer_email,
            customer_phone=customer_phone,
            customer_address=customer_address,
            customer_gstin=customer_gstin,
            place_of_supply=place_of_supply,
        )

    def create(self, validated_data):
        items_data = validated_data.pop('items')
        customer = self._resolve_customer(validated_data)
        if customer:
            validated_data['customer'] = customer
            if not validated_data.get('customer_name'):
                validated_data['customer_name'] = customer.name
            if not validated_data.get('customer_address') and customer.address:
                validated_data['customer_address'] = customer.address
            if not validated_data.get('customer_gstin') and customer.gstin:
                validated_data['customer_gstin'] = customer.gstin
        tenant = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
        validated_data['created_by'] = tenant
        
        from billing.sequence_service import assign_document_number, DuplicateDocumentNumber, document_status_from
        try:
            validated_data['order_number'] = assign_document_number(
                tenant,
                'sales_order',
                validated_data.get('order_number'),
                status=document_status_from(validated_data, self, default='new'),
                on_collision='conflict',
            )
        except DuplicateDocumentNumber as exc:
            _raise_number_conflict(exc)

        # Pop leftover write-only fields
        validated_data.pop('invoice_number', None)
        validated_data.pop('invoice_date', None)

        order = SalesOrder.objects.create(**validated_data)
        
        for i, item_data in enumerate(items_data):
            item_data.pop('id', None)
            item_data['sort_order'] = i
            SalesOrderItem.objects.create(order=order, **item_data)

        if items_data:
            from billing.sync_service import DocumentSyncService
            from billing.round_off import compute_round_off
            total = sum(
                (
                    DocumentSyncService.calculate_line_gross(
                        item.quantity, item.price, item.discount, item.tax
                    )
                    for item in order.items.all()
                    if getattr(item, 'row_type', 'item') != 'note'
                ),
                Decimal('0.00'),
            )
            existing_ro = Decimal(str(order.round_off or 0))
            order.total_amount, order.round_off = compute_round_off(total, apply=(existing_ro != 0))
            order.save(update_fields=['total_amount', 'round_off'])
            
        return order

    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        
        # Handle customer name change — link existing only; never auto-create.
        if 'customer_name' in validated_data or 'customer_gstin' in validated_data:
            customer = self._resolve_customer(validated_data)
            instance.customer = customer
            if customer:
                if not validated_data.get('customer_name'):
                    validated_data['customer_name'] = customer.name
                if not validated_data.get('customer_gstin') and customer.gstin:
                    validated_data['customer_gstin'] = customer.gstin
        # Pop leftover write-only fields
        validated_data.pop('customer_email', None)
        validated_data.pop('customer_phone', None)
        validated_data.pop('invoice_number', None)
        validated_data.pop('invoice_date', None)

        from billing.sequence_service import assign_document_number, DuplicateDocumentNumber, document_status_from, is_placeholder_number
        request_status = document_status_from(validated_data, self, default='new')
        candidate = validated_data.get('order_number', instance.order_number)
        if is_placeholder_number(candidate) or candidate != instance.order_number:
            try:
                validated_data['order_number'] = assign_document_number(
                    instance.created_by,
                    'sales_order',
                    candidate,
                    status=request_status,
                    exclude_pk=instance.pk,
                    on_collision='allocate',
                )
            except DuplicateDocumentNumber as exc:
                _raise_number_conflict(exc)

        # Update scalar fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        # Sync items and propagate bidirectionally
        if items_data is not None:
            from billing.sync_service import DocumentSyncService
            DocumentSyncService.sync_document_items(instance, items_data, user=instance.created_by)

        return instance

class DeliveryChallanItemSerializer(TenantScopedSerializerMixin, UQCQuantityMixin, serializers.ModelSerializer):
    tenant_field_map = {'product': 'created_by', 'batch': 'product__created_by'}
    id = serializers.IntegerField(required=False, allow_null=True)
    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all(), required=False, allow_null=True)
    row_type = serializers.CharField(required=False, default='item')
    sort_order = serializers.IntegerField(required=False, default=0, min_value=0)
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_detail = serializers.SerializerMethodField(read_only=True)
    batch = serializers.PrimaryKeyRelatedField(queryset=ProductBatch.objects.all(), required=False, allow_null=True)
    description = serializers.CharField(required=False, allow_blank=True, default='')
    source_item_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = DeliveryChallanItem
        fields = [
            'id',
            'sort_order',
            'row_type',
            'product',
            'product_name',
            'product_detail',
            'description',
            'quantity',
            'free_quantity',
            'unit',
            'price',
            'discount',
            'tax',
            'amount',
            'hsn_sac_code',
            'batch',
            'source_item_id',
        ]

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['row_type'] = getattr(instance, 'row_type', 'item') or 'item'
        ret['product_name'] = instance.product.name if instance.product else (instance.description or 'Note')
        ret['product_description'] = instance.description or ((instance.product.description if instance.product else '') or '')
        return ret

    def get_product_detail(self, obj):
        if not obj.product:
            return None
        return {
            "id": str(obj.product.id),
            "name": obj.product.name,
            "description": getattr(obj.product, 'description', '') or '',
            "hsn_sac_code": getattr(obj.product, 'hsn_sac_code', '') or '',
            "unit": getattr(obj.product, 'unit', 'pcs') or 'pcs',
            "manufacturer": getattr(obj.product, 'manufacturer', '') or '',
        }

    def _get_tenant(self):
        request = self.context.get('request')
        if not request or not hasattr(request, 'user'):
            raise serializers.ValidationError({'product': 'Authentication required.'})
        return getattr(request.user, 'active_tenant', request.user)

    def to_internal_value(self, data):
        mutable = dict(data)
        if 'product_description' in mutable and not mutable.get('description'):
            mutable['description'] = mutable.get('product_description') or ''

        row_type = mutable.get('row_type', 'item')
        product_value = mutable.get('product') or mutable.get('product_name')
        if row_type == 'note' or (not product_value and mutable.get('description')):
            mutable['row_type'] = 'note'
            mutable['product'] = None
            mutable['quantity'] = 0
            mutable['free_quantity'] = 0
            mutable['price'] = 0
            mutable['discount'] = 0
            mutable['tax'] = 0
            mutable['amount'] = 0
            mutable['unit'] = ''
            mutable['hsn_sac_code'] = ''
            mutable['batch'] = None
            return super().to_internal_value(mutable)

        if not product_value or not str(product_value).strip():
            raise serializers.ValidationError({'product': 'Product is required.'})

        tenant = self._get_tenant()
        can_auto_create = can_auto_create_inventory_product(tenant)
        product_obj = None

        if isinstance(product_value, str):
            product_value = product_value.strip()

        try:
            product_uuid = UUID(str(product_value))
            product_obj = Product.objects.filter(id=product_uuid, created_by=tenant).first()
            if not product_obj:
                raise serializers.ValidationError({'product': f'Product with ID {product_uuid} does not exist.'})
            if mutable.get('sync_to_inventory') or mutable.get('update_inventory'):
                product_name_input = mutable.get('product_name') or mutable.get('name')
                if product_name_input and str(product_name_input).strip() and product_obj.name != str(product_name_input).strip():
                    product_obj.name = str(product_name_input).strip()
                    product_obj.save(update_fields=['name'])
        except (ValueError, TypeError):
            product_name = str(product_value).strip()
            product_obj = Product.objects.filter(name__iexact=product_name, created_by=tenant).first()

            if product_obj:
                if mutable.get('sync_to_inventory') or mutable.get('update_inventory'):
                    updated_fields = []
                    for field in ['hsn_sac_code', 'unit', 'price', 'tax']:
                        field_value = mutable.get(field)
                        if field_value is None:
                            continue
                        if isinstance(field_value, str) and not field_value.strip():
                            continue
                        setattr(product_obj, field, field_value)
                        updated_fields.append(field)
                    if updated_fields:
                        product_obj.save(update_fields=updated_fields)
            else:
                if not can_auto_create:
                    raise serializers.ValidationError({
                        'product': 'Only Pro and above plans can create new inventory products.'
                    })
                confirm_create = mutable.get('confirm_create_product') in (True, 'true', 'True', '1', 1)
                if not confirm_create:
                    raise serializers.ValidationError({
                        'product': (
                            f'Product "{product_name}" was not found. '
                            'Confirm catalog create (confirm_create_product=true) or pass a product UUID.'
                        )
                    })
                product_obj = Product.objects.create(
                    name=product_name,
                    hsn_sac_code=mutable.get('hsn_sac_code') or '',
                    unit=mutable.get('unit') or 'pcs',
                    price=mutable.get('price') or 0,
                    tax=mutable.get('tax') or 0,
                    stock=0,
                    created_by=tenant,
                )

        mutable['product'] = str(product_obj.id)
        return super().to_internal_value(mutable)


class DeliveryChallanSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    items = DeliveryChallanItemSerializer(many=True, required=False)
    customer_name = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    customer_address = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    customer_gstin = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    customer_details = serializers.SerializerMethodField(read_only=True)
    sales_order_number = serializers.CharField(source='sales_order.order_number', read_only=True, allow_null=True)
    sales_order_details = serializers.SerializerMethodField(read_only=True)
    challan_number = serializers.CharField(required=False, allow_blank=True)
    created_by = serializers.PrimaryKeyRelatedField(read_only=True)
    converted_invoice_number = serializers.CharField(source='converted_invoice.invoice_number', read_only=True, default='')

    def validate_customer_gstin(self, value):
        from billing.gst_utils import validate_gstin_format, GSTIN_INVALID_MSG
        try:
            return validate_gstin_format(value, legacy=_legacy_customer_gstins(self)) or None
        except ValueError as exc:
            raise serializers.ValidationError(str(exc) or GSTIN_INVALID_MSG)

    def validate(self, attrs):
        customer = attrs.get('customer')
        cust_name = (attrs.get('customer_name') or '').strip()
        cust_gstin = (attrs.get('customer_gstin') or '').strip()
        if not cust_name and not cust_gstin and not customer and not (self.instance and (getattr(self.instance, 'customer_id', None) or getattr(self.instance, 'customer_name', None))):
            raise serializers.ValidationError({
                'customer_name': 'Please enter or select a customer.'
            })
        return attrs

    class Meta:
        model = DeliveryChallan
        fields = [
            'id',
            'challan_number',
            'date',
            'customer',
            'customer_name',
            'customer_address',
            'customer_gstin',
            'customer_details',
            'delivery_address',
            'vehicle_number',
            'transport_mode',
            'eway_bill_number',
            'po_number',
            'po_date',
            'sales_order',
            'sales_order_number',
            'sales_order_details',
            'warehouse',
            'total_amount',
            'round_off',
            'additional_charges',
            'status',
            'is_billed',
            'converted_invoice',
            'converted_invoice_number',
            'notes',
            'bank_account_id',
            'template_id',
            'items',
            'created_by',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at', 'created_by', 'is_billed', 'converted_invoice', 'converted_invoice_number']

    def get_customer_details(self, obj):
        if obj.customer:
            return {
                "id": str(obj.customer.id),
                "name": obj.customer.name,
                "address": obj.customer.address or "",
                "phone": getattr(obj.customer, 'phone', '') or '',
                "email": getattr(obj.customer, 'email', '') or '',
                "gstin": getattr(obj.customer, 'gstin', '') or '',
                "state": getattr(obj.customer, 'state', '') or '',
            }
        return {
            "name": obj.customer_name or "",
            "address": obj.customer_address or "",
            "gstin": obj.customer_gstin or "",
        }

    def get_sales_order_details(self, obj):
        if obj.sales_order:
            return {
                "id": str(obj.sales_order.id),
                "order_number": obj.sales_order.order_number,
                "date": str(obj.sales_order.date),
                "stage": obj.sales_order.stage,
                "total_amount": str(obj.sales_order.total_amount),
            }
        return None

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        from billing.sequence_service import display_document_number
        ret['display_number'] = display_document_number(instance.challan_number)
        ret['invoice_number'] = instance.challan_number
        ret['invoice_date'] = str(instance.date) if instance.date else ''
        return ret

    @staticmethod
    def _calculate_line_amount(item_data):
        if item_data.get('row_type') == 'note':
            return Decimal('0.00')
        from billing.sync_service import DocumentSyncService
        return DocumentSyncService.calculate_line_amount(
            item_data.get('quantity', 0),
            item_data.get('price', 0),
            item_data.get('discount', 0),
            item_data.get('tax', 0),
        )

    @staticmethod
    def _calculate_line_gross(item_data):
        if item_data.get('row_type') == 'note':
            return Decimal('0.00')
        from billing.sync_service import DocumentSyncService
        return DocumentSyncService.calculate_line_gross(
            item_data.get('quantity', 0),
            item_data.get('price', 0),
            item_data.get('discount', 0),
            item_data.get('tax', 0),
        )

    def create(self, validated_data):
        items_data = validated_data.pop('items', [])
        user = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
        validated_data['created_by'] = user

        is_draft = validated_data.get('status') == 'draft'
        ch_num = validated_data.get('challan_number')
        from billing.sequence_service import assign_document_number, DuplicateDocumentNumber, document_status_from
        raw_prefix = self.context['request'].data.get('prefix') if 'request' in self.context else None
        raw_prefix = raw_prefix or None
        try:
            validated_data['challan_number'] = assign_document_number(
                user,
                'delivery_challan',
                ch_num,
                status=document_status_from(validated_data, self, default='open'),
                prefix=raw_prefix,
                on_collision='conflict',
            )
        except DuplicateDocumentNumber as exc:
            _raise_number_conflict(exc)


        # Link or create customer globally
        cust_name = validated_data.get('customer_name')
        if not validated_data.get('customer') and (cust_name or validated_data.get('customer_gstin')):
            customer = resolve_or_create_customer(
                user=user,
                customer_name=cust_name,
                customer_address=validated_data.get('customer_address'),
                customer_gstin=validated_data.get('customer_gstin'),
                place_of_supply=validated_data.get('place_of_supply'),
            )
            validated_data['customer'] = customer

        # Calculate line amounts and total (gross = amount after disc + tax)
        total = Decimal('0.00')
        processed_items = []
        for item_data in items_data:
            line_amt = self._calculate_line_amount(item_data)
            item_data['amount'] = line_amt
            total += self._calculate_line_gross(item_data)
            processed_items.append(item_data)

        round_off = Decimal(str(validated_data.get('round_off', Decimal('0.00')) or 0))
        from billing.round_off import compute_round_off
        validated_data['total_amount'], validated_data['round_off'] = compute_round_off(
            total, apply=(round_off != 0)
        )

        challan = DeliveryChallan.objects.create(**validated_data)

        for i, item_data in enumerate(processed_items):
            item_data.pop('id', None)
            item_data['sort_order'] = i
            DeliveryChallanItem.objects.create(challan=challan, **item_data)

        # Deduct stock for dispatched goods only if confirmed (not a draft)
        if not is_draft:
            target_warehouse = challan.warehouse
            for item in challan.items.all():
                eff_qty = (item.quantity or 0) + (item.free_quantity or 0)
                if item.product_id and eff_qty > 0:
                    Product.objects.filter(pk=item.product_id).update(stock=F('stock') - eff_qty)
                    if item.batch and target_warehouse:
                        sp, _ = StockPoint.objects.get_or_create(
                            batch=item.batch, warehouse=target_warehouse, defaults={'quantity': 0}
                        )
                        StockPoint.objects.filter(pk=sp.pk).update(quantity=F('quantity') - eff_qty)

        return challan

    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)

        old_status = instance.status
        new_status = validated_data.get('status', old_status)
        is_draft_promotion = (
            old_status == 'draft'
            or (instance.challan_number and str(instance.challan_number).startswith('D-DC-'))
        ) and new_status not in ['draft', 'cancelled']
        if is_draft_promotion:
            from billing.sequence_service import assign_document_number, DuplicateDocumentNumber
            raw_prefix = self.context['request'].data.get('prefix') if 'request' in self.context else None
            candidate = validated_data.get('challan_number') or instance.challan_number
            try:
                instance.challan_number = assign_document_number(
                    instance.created_by,
                    'delivery_challan',
                    candidate,
                    status=new_status,
                    exclude_pk=instance.pk,
                    prefix=raw_prefix,
                    on_collision='allocate',
                )
            except DuplicateDocumentNumber as exc:
                _raise_number_conflict(exc)
            validated_data.pop('challan_number', None)

        if 'customer_name' in validated_data or 'customer_gstin' in validated_data:
            customer = resolve_or_create_customer(
                user=instance.created_by,
                customer_name=validated_data.get('customer_name', instance.customer_name),
                customer_address=validated_data.get('customer_address', instance.customer_address),
                customer_gstin=validated_data.get('customer_gstin', instance.customer_gstin),
            )
            if customer:
                instance.customer = customer
                validated_data['customer'] = customer

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if items_data is not None:
            from billing.sync_service import DocumentSyncService
            DocumentSyncService.sync_document_items(instance, items_data, user=instance.created_by)

        # Deduct stock if promoting from draft to confirmed/open
        if is_draft_promotion:
            target_warehouse = instance.warehouse
            for item in instance.items.all():
                eff_qty = (item.quantity or 0) + (item.free_quantity or 0)
                if item.product_id and eff_qty > 0:
                    Product.objects.filter(pk=item.product_id).update(stock=F('stock') - eff_qty)
                    if item.batch and target_warehouse:
                        sp, _ = StockPoint.objects.get_or_create(
                            batch=item.batch, warehouse=target_warehouse, defaults={'quantity': 0}
                        )
                        StockPoint.objects.filter(pk=sp.pk).update(quantity=F('quantity') - eff_qty)

        return instance

class PurchaseIndentItemSerializer(TenantScopedSerializerMixin, UQCQuantityMixin, serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    
    class Meta:
        model = PurchaseIndentItem
        fields = ['id', 'product', 'product_name', 'required_quantity']

class PurchaseIndentSerializer(serializers.ModelSerializer):
    items = PurchaseIndentItemSerializer(many=True)
    created_by = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = PurchaseIndent
        fields = ['id', 'date', 'description', 'status', 'items', 'created_by', 'created_at']
        read_only_fields = ['id', 'created_at', 'created_by']

    def create(self, validated_data):
        items_data = validated_data.pop('items')
        validated_data['created_by'] = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
        
        indent = PurchaseIndent.objects.create(**validated_data)
        
        for item_data in items_data:
            PurchaseIndentItem.objects.create(indent=indent, **item_data)
            
        return indent


class QuotationItemSerializer(TenantScopedSerializerMixin, UQCQuantityMixin, serializers.ModelSerializer):
    tenant_field_map = {'product': 'created_by', 'batch': 'product__created_by'}
    id = serializers.IntegerField(required=False, allow_null=True)
    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all(), required=False, allow_null=True)
    row_type = serializers.CharField(required=False, default='item')
    sort_order = serializers.IntegerField(required=False, default=0, min_value=0)
    product_name = serializers.CharField(source='product.name', read_only=True)
    description = serializers.CharField(required=False, allow_blank=True, default='')
    source_item_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = QuotationItem
        fields = [
            'id',
            'sort_order',
            'row_type',
            'product',
            'product_name',
            'description',
            'quantity',
            'free_quantity',
            'unit',
            'price',
            'discount',
            'tax',
            'amount',
            'hsn_sac_code',
            'batch',
            'approval_status',
            'converted_to_order',
            'source_item_id',
        ]
        read_only_fields = ['converted_to_order']

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['row_type'] = getattr(instance, 'row_type', 'item') or 'item'
        ret['product_name'] = instance.product.name if instance.product else (instance.description or 'Note')
        ret['product_description'] = instance.description or ((instance.product.description if instance.product else '') or '')
        if instance.product:
            ret['product_detail'] = {
                'id': str(instance.product.id),
                'name': instance.product.name,
                'price': str(instance.product.price),
                'tax': str(instance.product.tax),
                'hsn_sac_code': instance.product.hsn_sac_code,
                'unit': instance.product.unit,
            }
        return ret


    def _get_tenant(self):
        request = self.context.get('request')
        if not request or not hasattr(request, 'user'):
            raise serializers.ValidationError({'product': 'Authentication required.'})
        return getattr(request.user, 'active_tenant', request.user)

    def to_internal_value(self, data):
        mutable = dict(data)
        if 'product_description' in mutable and not mutable.get('description'):
            mutable['description'] = mutable.get('product_description') or ''

        row_type = mutable.get('row_type', 'item')
        product_value = mutable.get('product') or mutable.get('product_name')
        if row_type == 'note' or (not product_value and mutable.get('description')):
            mutable['row_type'] = 'note'
            mutable['product'] = None
            mutable['quantity'] = 0
            mutable['free_quantity'] = 0
            mutable['price'] = 0
            mutable['discount'] = 0
            mutable['tax'] = 0
            mutable['amount'] = 0
            mutable['unit'] = ''
            mutable['hsn_sac_code'] = ''
            mutable['batch'] = None
            return super().to_internal_value(mutable)

        if not product_value or not str(product_value).strip():
            raise serializers.ValidationError({'product': 'Product is required.'})

        tenant = self._get_tenant()
        can_auto_create_inventory = can_auto_create_inventory_product(tenant)
        product_obj = None

        if isinstance(product_value, str):
            product_value = product_value.strip()

        try:
            product_uuid = UUID(str(product_value))
            product_obj = Product.objects.filter(id=product_uuid, created_by=tenant).first()
            if not product_obj:
                raise serializers.ValidationError({'product': f'Product with ID {product_uuid} does not exist.'})
            if mutable.get('sync_to_inventory') or mutable.get('update_inventory'):
                product_name_input = mutable.get('product_name') or mutable.get('name')
                if product_name_input and str(product_name_input).strip() and product_obj.name != str(product_name_input).strip():
                    product_obj.name = str(product_name_input).strip()
                    product_obj.save(update_fields=['name'])
        except (ValueError, TypeError):
            product_name = str(product_value).strip()
            product_obj = Product.objects.filter(name__iexact=product_name, created_by=tenant).first()

            if product_obj:
                if mutable.get('sync_to_inventory') or mutable.get('update_inventory'):
                    updated_fields = []
                    for field in ['hsn_sac_code', 'unit', 'price', 'tax']:
                        field_value = mutable.get(field)
                        if field_value is None:
                            continue
                        if isinstance(field_value, str) and not field_value.strip():
                            continue
                        setattr(product_obj, field, field_value)
                        updated_fields.append(field)
                    if updated_fields:
                        product_obj.save(update_fields=updated_fields)
            else:
                if not can_auto_create_inventory:
                    raise serializers.ValidationError({
                        'product': 'Only Pro and above plans can create new inventory products from quotation forms.'
                    })
                product_obj = Product.objects.create(
                    name=product_name,
                    hsn_sac_code=mutable.get('hsn_sac_code') or '',
                    unit=mutable.get('unit') or 'pcs',
                    price=mutable.get('price') or 0,
                    tax=mutable.get('tax') or 0,
                    stock=0,
                    created_by=tenant,
                )

        mutable['product'] = str(product_obj.id)
        return super().to_internal_value(mutable)


class QuotationSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    items = QuotationItemSerializer(many=True, required=False)
    customer_name = serializers.CharField(required=False, allow_blank=True)
    customer_email = serializers.EmailField(write_only=True, required=False, allow_blank=True, allow_null=True)
    customer_phone = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True)
    customer_gstin = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True)
    customer_details = serializers.SerializerMethodField(read_only=True)
    converted_orders = serializers.SerializerMethodField(read_only=True)

    quotation_number = serializers.CharField(required=False, allow_blank=True)
    quotation_date = serializers.DateField(required=False, allow_null=True)

    # Compatibility aliases to keep the existing UI payload working.
    invoice_number = serializers.CharField(write_only=True, required=False, allow_blank=True)
    invoice_date = serializers.DateField(write_only=True, required=False, allow_null=True)
    challan_number = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True)
    challan_date = serializers.DateField(write_only=True, required=False, allow_null=True)

    def validate_customer_gstin(self, value):
        from billing.gst_utils import validate_gstin_format, GSTIN_INVALID_MSG
        try:
            return validate_gstin_format(value, legacy=_legacy_customer_gstins(self)) or None
        except ValueError as exc:
            raise serializers.ValidationError(str(exc) or GSTIN_INVALID_MSG)

    class Meta:
        model = Quotation
        fields = [
            'id',
            'customer',
            'customer_name',
            'customer_details',
            'customer_email',
            'customer_phone',
            'customer_gstin',
            'customer_address',
            'quotation_number',
            'quotation_date',
            'invoice_number',
            'invoice_date',
            'challan_number',
            'challan_date',
            'due_date',
            'po_number',
            'po_date',
            'delivery_address',
            'status',
            'place_of_supply',
            'gst_treatment',
            'journal',
            'warehouse',
            'total_amount',
            'round_off',
            'additional_charges',
            'bank_account_id',
            'template_id',
            'items',
            'converted_orders',
            'created_by',
            'created_at',
        ]
        read_only_fields = ['created_by', 'created_at']

    def get_customer_details(self, obj):
        if not obj.customer:
            return None
        return {
            'id': str(obj.customer.id),
            'name': obj.customer.name,
            'email': obj.customer.email,
            'phone': obj.customer.phone,
            'address': obj.customer.address,
            'gstin': obj.customer.gstin,
            'state': obj.customer.state,
        }

    def get_converted_orders(self, obj):
        orders = obj.sales_orders.all()
        return [
            {
                'id': str(order.id),
                'order_number': order.order_number,
            }
            for order in orders
        ]

    def to_internal_value(self, data):
        # Shared forms can send extra invoice-only keys; ignore unknown fields.
        if hasattr(data, 'copy'):
            mutable = data.copy()
            allowed = set(self.fields.keys())
            for key in list(mutable.keys()):
                if key not in allowed:
                    mutable.pop(key, None)
            data = mutable
        else:
            data = dict(data)
        if 'total_amount' in data and data['total_amount'] is not None and str(data['total_amount']).strip():
            try:
                data['total_amount'] = f"{Decimal(str(data['total_amount'])).quantize(Decimal('0.01')):.2f}"
            except Exception:
                pass
        if 'round_off' in data and data['round_off'] is not None and str(data['round_off']).strip():
            try:
                data['round_off'] = f"{Decimal(str(data['round_off'])).quantize(Decimal('0.01')):.2f}"
            except Exception:
                pass
        return super().to_internal_value(data)

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        from billing.sequence_service import display_document_number
        ret['quotation_number'] = instance.quotation_number
        ret['invoice_number'] = instance.quotation_number
        ret['quotation_date'] = str(instance.quotation_date) if instance.quotation_date else None
        ret['invoice_date'] = str(instance.quotation_date) if instance.quotation_date else None
        ret['display_number'] = display_document_number(instance.quotation_number)
        return ret


    def validate(self, attrs):
        # Map invoice aliases to quotation fields for compatibility.
        if attrs.get('invoice_number') and not attrs.get('quotation_number'):
            attrs['quotation_number'] = attrs.pop('invoice_number')
        else:
            attrs.pop('invoice_number', None)

        if attrs.get('invoice_date') and not attrs.get('quotation_date'):
            attrs['quotation_date'] = attrs.pop('invoice_date')
        else:
            attrs.pop('invoice_date', None)

        # Ignore sales-invoice-only fields sent by the shared form.
        attrs.pop('challan_number', None)
        attrs.pop('challan_date', None)

        # Provide safe defaults so shared form edge-cases do not hard-fail create.
        if self.instance is None:
            if not attrs.get('quotation_number'):
                attrs['quotation_number'] = f"QT-{date.today().strftime('%Y%m%d')}-AUTO"
            if not attrs.get('quotation_date'):
                attrs['quotation_date'] = date.today()

        customer = attrs.get('customer')
        customer_name = (attrs.get('customer_name') or '').strip()
        customer_gstin = (attrs.get('customer_gstin') or '').strip()
        if not customer and not customer_name and not customer_gstin and not (self.instance and (getattr(self.instance, 'customer_id', None) or getattr(self.instance, 'customer_name', None))):
            raise serializers.ValidationError({
                'customer_name': 'Please enter or select a customer.'
            })

        return attrs

    def _resolve_customer(self, validated_data):
        user = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
        customer_name = validated_data.get('customer_name')
        customer_email = validated_data.pop('customer_email', None)
        customer_phone = validated_data.pop('customer_phone', None)
        customer_gstin = validated_data.pop('customer_gstin', None)
        customer_address = validated_data.get('customer_address')
        place_of_supply = validated_data.get('place_of_supply')

        return resolve_or_create_customer(
            user=user,
            customer_name=customer_name,
            customer_email=customer_email,
            customer_phone=customer_phone,
            customer_address=customer_address,
            customer_gstin=customer_gstin,
            place_of_supply=place_of_supply,
        )

    def create(self, validated_data):
        items_data = validated_data.pop('items', [])
        customer = self._resolve_customer(validated_data)
        validated_data['customer'] = customer
        tenant = self.context['request'].user.active_tenant
        validated_data['created_by'] = tenant

        q_num = validated_data.get('quotation_number')
        from billing.sequence_service import assign_document_number, DuplicateDocumentNumber, document_status_from
        raw_prefix = self.context['request'].data.get('prefix', 'QT-') if 'request' in self.context else 'QT-'
        if q_num and 'AUTO' in str(q_num):
            q_num = None
        try:
            validated_data['quotation_number'] = assign_document_number(
                tenant,
                'quotation',
                q_num,
                status=document_status_from(validated_data, self, default='draft'),
                prefix=raw_prefix,
                on_collision='conflict',
            )
        except DuplicateDocumentNumber as exc:
            _raise_number_conflict(exc)

        quotation = Quotation.objects.create(**validated_data)
        from billing.sync_service import DocumentSyncService
        for i, item_data in enumerate(items_data):
            item_data.pop('id', None)
            item_data['sort_order'] = i
            if item_data.get('row_type') != 'note':
                item_data['amount'] = DocumentSyncService.calculate_line_amount(
                    item_data.get('quantity', 0),
                    item_data.get('price', 0),
                    item_data.get('discount', 0),
                    item_data.get('tax', 0),
                )
            QuotationItem.objects.create(quotation=quotation, **item_data)

        if items_data:
            total = sum(
                (
                    DocumentSyncService.calculate_line_gross(
                        item.quantity, item.price, item.discount, item.tax
                    )
                    for item in quotation.items.all()
                    if getattr(item, 'row_type', 'item') != 'note'
                ),
                Decimal('0.00'),
            )
            from billing.round_off import compute_round_off
            existing_ro = Decimal(str(quotation.round_off or 0))
            quotation.total_amount, quotation.round_off = compute_round_off(
                total, apply=(existing_ro != 0)
            )
            quotation.save(update_fields=['total_amount', 'round_off'])

        return quotation

    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        had_customer_name = 'customer_name' in validated_data
        customer = self._resolve_customer(validated_data)
        if had_customer_name:
            instance.customer = customer

        old_status = instance.status
        new_status = validated_data.get('status', old_status)
        is_draft_promotion = (
            old_status == 'draft'
            or (instance.quotation_number and str(instance.quotation_number).startswith('D-QT-'))
        ) and new_status not in ['draft', 'cancelled', 'rejected']
        if is_draft_promotion:
            from billing.sequence_service import assign_document_number, DuplicateDocumentNumber
            candidate = validated_data.get('quotation_number') or instance.quotation_number
            try:
                instance.quotation_number = assign_document_number(
                    instance.created_by,
                    'quotation',
                    candidate,
                    status=new_status,
                    exclude_pk=instance.pk,
                    on_collision='allocate',
                )
            except DuplicateDocumentNumber as exc:
                _raise_number_conflict(exc)
            validated_data.pop('quotation_number', None)
            validated_data.pop('invoice_number', None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if new_status == 'approved':
            instance.items.filter(approval_status='pending').update(approval_status='approved')

        if items_data is not None:
            from billing.sync_service import DocumentSyncService
            DocumentSyncService.sync_document_items(instance, items_data, user=instance.created_by)

        return instance
