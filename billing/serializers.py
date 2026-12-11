from billing.uqc import UQCQuantityMixin
from rest_framework import serializers
from cenvoras.serializer_fields import TenantScopedSerializerMixin
from rest_framework.exceptions import APIException
from .models import PurchaseBill, PurchaseBillItem, SalesInvoice, SalesInvoiceItem, Customer, Vendor, Payment
from .models_sidecar import TransactionMeta, SalesOrder, SalesOrderItem, DeliveryChallan, DeliveryChallanItem, PurchaseIndent, PurchaseIndentItem, InvoiceSettings
from .serializers_sidecar import TransactionMetaSerializer, SalesOrderSerializer, DeliveryChallanSerializer, PurchaseIndentSerializer, InvoiceSettingsSerializer
from inventory.models import Product, ProductBatch
from cenvoras.constants import IndianStates
from subscription.services import can_auto_create_inventory_product
from django.db import transaction, IntegrityError
from django.db.models import F, Sum
import re
import uuid
from decimal import Decimal


def _raise_number_conflict(exc):
    error = APIException({'error': str(exc), 'details': str(exc)})
    error.status_code = 409
    raise error


GST_STATE_CODE_TO_ALPHA = {
    '01': IndianStates.JAMMU_AND_KASHMIR,
    '02': IndianStates.HIMACHAL_PRADESH,
    '03': IndianStates.PUNJAB,
    '04': IndianStates.CHANDIGARH,
    '05': IndianStates.UTTARAKHAND,
    '06': IndianStates.HARYANA,
    '07': IndianStates.DELHI,
    '08': IndianStates.RAJASTHAN,
    '09': IndianStates.UTTAR_PRADESH,
    '10': IndianStates.BIHAR,
    '11': IndianStates.SIKKIM,
    '12': IndianStates.ARUNACHAL_PRADESH,
    '13': IndianStates.NAGALAND,
    '14': IndianStates.MANIPUR,
    '15': IndianStates.MIZORAM,
    '16': IndianStates.TRIPURA,
    '17': IndianStates.MEGHALAYA,
    '18': IndianStates.ASSAM,
    '19': IndianStates.WEST_BENGAL,
    '20': IndianStates.JHARKHAND,
    '21': IndianStates.ODISHA,
    '22': IndianStates.CHHATTISGARH,
    '23': IndianStates.MADHYA_PRADESH,
    '24': IndianStates.GUJARAT,
    '26': IndianStates.DADRA_AND_NAGAR_HAVELI_AND_DAMAN_AND_DIU,
    '27': IndianStates.MAHARASHTRA,
    '29': IndianStates.KARNATAKA,
    '30': IndianStates.GOA,
    '31': IndianStates.LAKSHADWEEP,
    '32': IndianStates.KERALA,
    '33': IndianStates.TAMIL_NADU,
    '34': IndianStates.PUDUCHERRY,
    '35': IndianStates.ANDAMAN_AND_NICOBAR_ISLANDS,
    '36': IndianStates.TELANGANA,
    '37': IndianStates.ANDHRA_PRADESH,
    '38': IndianStates.LADAKH,
}


def normalize_indian_state_choice(value):
    if value is None:
        return value
    raw = str(value).strip()
    if not raw:
        return None

    # Support GST numeric codes (e.g. 29 -> KA) and decorated values (e.g. 29-Karnataka)
    numeric = raw.split('-', 1)[0].strip()
    if numeric.isdigit():
        numeric = numeric.zfill(2)
        mapped = GST_STATE_CODE_TO_ALPHA.get(numeric)
        if mapped:
            return mapped

    upper = raw.upper()
    valid_choices = {choice for choice, _label in IndianStates.choices}
    if upper in valid_choices:
        return upper

    return raw


def _rebuild_sales_invoice_ledger(invoice_id):
    from ledger.models import GeneralLedgerEntry
    from ledger.services import AccountingService
    from django.db import transaction as db_transaction
    with db_transaction.atomic():
        sales_invoice = SalesInvoice.objects.select_related('customer').get(pk=invoice_id)
        # Drafts must never affect the ledger / balance sheet
        GeneralLedgerEntry.objects.filter(sales_invoice=sales_invoice).delete()
        if getattr(sales_invoice, 'status', None) != 'final':
            return
        AccountingService.create_sales_invoice_entries(sales_invoice)


def _rebuild_purchase_bill_ledger(bill_id):
    from ledger.models import GeneralLedgerEntry
    from ledger.services import AccountingService
    from django.db import transaction as db_transaction
    with db_transaction.atomic():
        purchase_bill = PurchaseBill.objects.select_related('vendor').get(pk=bill_id)
        GeneralLedgerEntry.objects.filter(purchase_bill=purchase_bill).delete()
        AccountingService.create_purchase_bill_entries(purchase_bill)

class ProductField(serializers.Field):
    def to_internal_value(self, value):
        if value is None:
            return None
        if not value or not str(value).strip():
            return None
        return value

    def to_representation(self, value):
        return str(value) if value is not None else None

class CustomerField(serializers.Field):
    def to_internal_value(self, value):
        if not value:
            raise serializers.ValidationError('Please select a customer')
        return value

    def to_representation(self, value):
        return str(value)

class PurchaseBillItemSerializer(TenantScopedSerializerMixin, UQCQuantityMixin, serializers.ModelSerializer):
    tenant_field_map = {'product': 'created_by', 'batch': 'product__created_by'}
    product = ProductField()
    product_detail = serializers.SerializerMethodField(read_only=True)
    hsn_sac_code = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    unit = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    price = serializers.DecimalField(required=False, allow_null=True, max_digits=10, decimal_places=2)
    description = serializers.CharField(required=False, allow_blank=True, default='')
    
    # Batch fields (Virtual fields, not mapped directly to model until to_internal_value)
    batch_number = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    expiry_date = serializers.DateField(required=False, allow_null=True)
    mrp = serializers.DecimalField(required=False, allow_null=True, max_digits=10, decimal_places=2)

    class Meta:
        model = PurchaseBillItem
        fields = [
            'id', 'product', 'product_detail', 'description', 'hsn_sac_code', 'unit',
            'quantity', 'free_quantity', 'price', 'amount', 'discount', 'tax',
            'batch_number', 'expiry_date', 'mrp', 'is_rcm', 'itc_blocked'
        ]

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['product_description'] = instance.description or (instance.product.description if instance.product else '') or ''
        ret['purchase_price'] = instance.price
        ret['price'] = instance.price
        ret['hsn_code'] = instance.hsn_sac_code or (instance.product.hsn_sac_code if instance.product else '')
        ret['product_name'] = instance.product.name if instance.product else ''
        if instance.batch:
            ret['batch_number'] = instance.batch.batch_number or ''
            ret['expiry_date'] = instance.batch.expiry_date
            ret['mrp'] = instance.batch.mrp
        else:
            ret['batch_number'] = ''
            ret['expiry_date'] = None
            ret['mrp'] = None
        return ret

    def get_product_detail(self, obj):
        if not obj.product:
            return None
        return {
            "id": str(obj.product.id),
            "name": obj.product.name,
            "hsn_sac_code": obj.product.hsn_sac_code,
            "unit": obj.product.unit,
        }

    def to_internal_value(self, data):
        if hasattr(data, 'copy'):
            data = data.copy()
        else:
            data = dict(data)
        if 'product_description' in data and not data.get('description'):
            data['description'] = data.get('product_description') or ''

        print("DEBUG product value:", data.get('product'), type(data.get('product')))
        product_value = data.get('product')
        if not product_value or not str(product_value).strip():
            raise serializers.ValidationError({'product': 'Product is required.'})
        user = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)

        try:
            uuid_obj = uuid.UUID(str(product_value))
            product = Product.objects.get(id=uuid_obj, created_by=user)
            # Update product fields if present in data
            updated = False
            for field in ['hsn_sac_code', 'unit', 'price', 'tax']:
                if field in data and data[field] is not None:
                    setattr(product, field, data[field])
                    updated = True
            if updated:
                product.save()
        except (ValueError, Product.DoesNotExist):
            # Not a UUID or not found, create new product
            defaults = {
                'hsn_sac_code': data.get('hsn_sac_code', ''),
                'unit': data.get('unit', 'pcs'),
                'price': data.get('price', 0),
                'tax': data.get('tax', 0),
                'created_by': user,
            }
            product, created = Product.objects.get_or_create(
                name=product_value,
                created_by=user,
                defaults=defaults
            )
        data['product'] = product
        
        # Handle Batch Logic
        batch_number = data.get('batch_number')
        if batch_number:
            print(f"DEBUG: Processing batch {batch_number} for product {product.name}")
            expiry_date = data.get('expiry_date')
            mrp = data.get('mrp', 0)
            cost_price = data.get('price', 0) # Cost is the purchase price
            
            batch, created = ProductBatch.objects.get_or_create(
                product=product,
                batch_number=batch_number,
                defaults={
                    'expiry_date': expiry_date,
                    'mrp': mrp,
                    'cost_price': cost_price,
                    'sale_price': mrp  # Default sale price to MRP if not specified
                }
            )
            # Update fields if batch exists but new info provided
            if not created:
                 if expiry_date: batch.expiry_date = expiry_date
                 if mrp: batch.mrp = mrp
                 batch.sale_price = mrp # Update sale price to MRP
                 batch.save()
            
            data['batch'] = batch

        validated_data = super().to_internal_value(data)
        if 'batch' in data:
            validated_data['batch'] = data['batch']
        
        # Remove write-only virtual fields that aren't in the model
        for field in ['batch_number', 'expiry_date', 'mrp']:
            validated_data.pop(field, None)
            
        return validated_data

class PurchaseBillSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    items = PurchaseBillItemSerializer(many=True)
    created_by = serializers.PrimaryKeyRelatedField(read_only=True)
    meta = TransactionMetaSerializer(required=False)
    vendor_display = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = PurchaseBill
        fields = [
            'id', 'bill_number', 'bill_date', 'due_date',
            'vendor', 'vendor_name', 'vendor_display', 'vendor_address', 'vendor_gstin', 'gst_treatment',
            'place_of_supply', 'warehouse', 'journal', 'is_reverse_charge', 'rcm_receipt_date',
            'total_amount', 'amount_paid', 'payment_status', 'round_off', 'additional_charges', 'created_by', 'created_at', 'items', 'meta'
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'amount_paid', 'payment_status']
        extra_kwargs = {'bill_number': {'required': False, 'allow_blank': True}}

    def get_vendor_display(self, obj):
        return obj.vendor.name if obj.vendor else obj.vendor_name

    def validate(self, data):
        items = data.get('items')
        if self.instance is None and (items is None or len(items) == 0):
            raise serializers.ValidationError({'items': 'At least one item is required.'})
        request = self.context.get('request')
        tenant = getattr(getattr(request, 'user', None), 'active_tenant', getattr(request, 'user', None)) if request else None
        vendor = data.get('vendor')
        vendor_name = (data.get('vendor_name') or '').strip()
        if not vendor and vendor_name and tenant:
            vendor = Vendor.objects.filter(name__iexact=vendor_name, created_by=tenant).first()
            if not vendor:
                raise serializers.ValidationError({
                    'vendor_name': 'Save this vendor first before creating a bill or purchase order.'
                })
        elif not vendor and self.instance is None:
            raise serializers.ValidationError({
                'vendor_name': 'Save this vendor first before creating a bill or purchase order.'
            })
        bill_number = data.get('bill_number', getattr(self.instance, 'bill_number', None))
        if tenant and bill_number:
            from billing.sequence_service import is_placeholder_number, number_taken, DuplicateDocumentNumber
            if not is_placeholder_number(bill_number):
                exclude_pk = self.instance.pk if self.instance else None
                if number_taken(tenant, 'purchase_bill', bill_number, exclude_pk=exclude_pk):
                    _raise_number_conflict(DuplicateDocumentNumber(bill_number, 'purchase_bill'))
        vendor_gstin = data.get('vendor_gstin') or (self.instance.vendor_gstin if self.instance else None)
        if not vendor_gstin and data.get('gst_treatment') in (None, '', 'registered'):
            data['gst_treatment'] = 'unregistered'

        # UAT P1 item 7 (Rudra CA): an unregistered vendor can't charge GST. Tax is locked at 0
        # on every line that isn't flagged "RCM applicable".
        if items is not None:
            from billing.itc import lock_unregistered_line_tax
            gstin = data.get('vendor_gstin', getattr(self.instance, 'vendor_gstin', None))
            if not gstin and vendor is not None:
                gstin = getattr(vendor, 'gstin', None)
            rcm_bill = data.get('is_reverse_charge', getattr(self.instance, 'is_reverse_charge', False))
            if lock_unregistered_line_tax(gstin, rcm_bill, items):
                self._tax_locked_unregistered = True

        # Store-level RBAC: ensure staff can only receive purchases into allowed warehouses
        wh = data.get('warehouse', getattr(self.instance, 'warehouse', None))
        if request and getattr(request, 'user', None) and wh:
            from users.warehouse_access import user_can_access_warehouse
            wh_id = wh.id if hasattr(wh, 'id') else wh
            if not user_can_access_warehouse(request.user, wh_id):
                raise serializers.ValidationError({
                    'warehouse': 'You are not authorized to record purchases for this warehouse/store.'
                })
        return data

    @classmethod
    def _vendor_payable(cls, item_data, bill_rcm=False):
        """What the vendor is owed for a line: taxable only on RCM lines (item 7), else taxable + tax."""
        if bill_rcm or item_data.get('is_rcm'):
            from billing.sync_service import DocumentSyncService
            return DocumentSyncService.calculate_line_amount(
                item_data.get('quantity', 0), item_data.get('price', 0), item_data.get('discount', 0),
                item_data.get('tax', 0)).quantize(Decimal('0.01'))
        return cls._calculate_line_gross(item_data)

    def validate_vendor_gstin(self, value):
        from billing.gst_utils import validate_gstin_format, GSTIN_INVALID_MSG
        legacy = [getattr(self.instance, 'vendor_gstin', None)]
        vendor_id = (self.initial_data or {}).get('vendor') if hasattr(self, 'initial_data') else None
        if vendor_id:
            request = self.context.get('request')
            tenant = getattr(request.user, 'active_tenant', request.user) if request and getattr(request, 'user', None) else None
            v_qs = Vendor.objects.filter(pk=vendor_id, created_by=tenant) if tenant else Vendor.objects.filter(pk=vendor_id)
            legacy += list(v_qs.values_list('gstin', flat=True)[:1])
        try:
            return validate_gstin_format(value, legacy=legacy) or None
        except ValueError as exc:
            raise serializers.ValidationError(str(exc) or GSTIN_INVALID_MSG)

    @staticmethod
    def _calculate_line_amount(item_data):
        from billing.sync_service import DocumentSyncService
        return DocumentSyncService.calculate_line_amount(
            item_data.get('quantity', 0),
            item_data.get('price', 0),
            item_data.get('discount', 0),
            item_data.get('tax', 0),
        )

    @staticmethod
    def _calculate_line_gross(item_data):
        from billing.sync_service import DocumentSyncService
        return DocumentSyncService.calculate_line_gross(
            item_data.get('quantity', 0),
            item_data.get('price', 0),
            item_data.get('discount', 0),
            item_data.get('tax', 0),
        )

    def create(self, validated_data):
        items_data = validated_data.pop('items')
        meta_data = validated_data.pop('meta', None)
        user = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
        
        # Smart Feature: Auto-create/sync vendor details
        vendor_name = validated_data.get('vendor_name')
        vendor_address = validated_data.get('vendor_address')
        vendor_gstin = validated_data.get('vendor_gstin')
        
        if vendor_name:
            vendor = Vendor.objects.filter(name__iexact=str(vendor_name).strip(), created_by=user).first()
            if not vendor:
                raise serializers.ValidationError({
                    'vendor_name': 'Save this vendor first before creating a bill or purchase order.'
                })
            updated = False
            if vendor_address and not vendor.address:
                vendor.address = vendor_address
                updated = True
            if vendor_gstin and not vendor.gstin:
                vendor.gstin = vendor_gstin
                updated = True
            if updated:
                vendor.save()
            validated_data['vendor'] = vendor
        
        # Default GST treatment to 'unregistered' if vendor has no valid GSTIN
        if not vendor_gstin and validated_data.get('gst_treatment') in (None, '', 'registered'):
            validated_data['gst_treatment'] = 'unregistered'
        
        # Recalculate total amount from items to ensure integrity (line amount + tax)
        _bill_rcm = bool(validated_data.get('is_reverse_charge'))
        recalculated_total = sum(
            (self._vendor_payable(item, _bill_rcm) for item in items_data),
            Decimal('0.00')
        )
        from billing.sync_service import DocumentSyncService
        raw_charges = validated_data.get('additional_charges', [])
        is_tax_locked = getattr(self, '_tax_locked_unregistered', False)
        charges, _, _, charges_gross = DocumentSyncService.process_additional_charges(raw_charges, is_tax_locked=is_tax_locked)
        validated_data['additional_charges'] = charges
        validated_data['total_amount'] = recalculated_total + charges_gross
        
        # Fix 500 Error: explicitly pass created_by to avoid IntegrityError
        validated_data['created_by'] = user
        if not validated_data.get('place_of_supply'):
            from billing.gst_utils import get_seller_state_code, CODE_TO_STATE_NAME
            buyer_code = get_seller_state_code(user)
            validated_data['place_of_supply'] = CODE_TO_STATE_NAME.get(buyer_code, buyer_code)

        from billing.sequence_service import assign_document_number, DuplicateDocumentNumber, document_status_from
        try:
            validated_data['bill_number'] = assign_document_number(
                user,
                'purchase_bill',
                validated_data.get('bill_number'),
                status=document_status_from(validated_data, self),
                on_collision='allocate',
            )
        except DuplicateDocumentNumber as exc:
            _raise_number_conflict(exc)
        
        try:
            purchase_bill = PurchaseBill.objects.create(**validated_data)
        except IntegrityError:
            from billing.sequence_service import DuplicateDocumentNumber
            _raise_number_conflict(DuplicateDocumentNumber(validated_data.get('bill_number'), 'purchase_bill'))
        for item_data in items_data:
            item_data['amount'] = self._calculate_line_amount(item_data)
            # Ensure price is passed as 'price' to the model (serializer uses 'price' field)
            PurchaseBillItem.objects.create(purchase_bill=purchase_bill, **item_data)
            prod = item_data.get('product')
            unit_price = item_data.get('price')
            if prod and unit_price is not None:
                try:
                    p_val = Decimal(str(unit_price))
                    if p_val > 0:
                        prod_pk = prod.pk if hasattr(prod, 'pk') else prod
                        Product.objects.filter(pk=prod_pk, created_by=user).update(price=p_val)
                except Exception:
                    pass

        # Refresh payment status in case amount_paid was provided
        purchase_bill.refresh_payment_status(save=True)

        tenant_id = getattr(user, 'id', None)
        transaction.on_commit(lambda bill_id=purchase_bill.id: _rebuild_purchase_bill_ledger(bill_id))
        if tenant_id:
            try:
                from inventory.views import invalidate_tenant_catalog
                transaction.on_commit(lambda tid=tenant_id: invalidate_tenant_catalog(tid))
            except Exception:
                pass
        try:
            from billing.hsn_learn import learn_hsn_gst_from_item_dicts
            learn_hsn_gst_from_item_dicts(user, items_data)
        except Exception:
            pass
        return purchase_bill

    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        user = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
        
        # Smart Feature: Auto-create/sync vendor details
        vendor_name = validated_data.get('vendor_name', instance.vendor_name)
        vendor_address = validated_data.get('vendor_address', instance.vendor_address)
        vendor_gstin = validated_data.get('vendor_gstin', instance.vendor_gstin)
        
        if vendor_name:
            vendor = Vendor.objects.filter(name__iexact=str(vendor_name).strip(), created_by=user).first()
            if not vendor:
                raise serializers.ValidationError({
                    'vendor_name': 'Save this vendor first before creating a bill or purchase order.'
                })
            updated = False
            if vendor_address and not vendor.address:
                vendor.address = vendor_address
                updated = True
            if vendor_gstin and not vendor.gstin:
                vendor.gstin = vendor_gstin
                updated = True
            if updated:
                vendor.save()
            validated_data['vendor'] = vendor

        # Default GST treatment to 'unregistered' if vendor has no valid GSTIN
        if not vendor_gstin and validated_data.get('gst_treatment') in (None, '', 'registered'):
            validated_data['gst_treatment'] = 'unregistered'

        from billing.sequence_service import assign_document_number, DuplicateDocumentNumber, document_status_from
        try:
            validated_data['bill_number'] = assign_document_number(
                user,
                'purchase_bill',
                validated_data.get('bill_number', instance.bill_number),
                status=document_status_from(validated_data, self),
                exclude_pk=instance.pk,
                on_collision='allocate',
            )
        except DuplicateDocumentNumber as exc:
            _raise_number_conflict(exc)
        
        # Update the purchase bill fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        # Delete existing items and create new ones
        if items_data is not None:
            instance.items.all().delete()
            for item_data in items_data:
                item_data['amount'] = self._calculate_line_amount(item_data)
                PurchaseBillItem.objects.create(purchase_bill=instance, **item_data)
                prod = item_data.get('product')
                unit_price = item_data.get('price')
                if prod and unit_price is not None:
                    try:
                        p_val = Decimal(str(unit_price))
                        if p_val > 0:
                            prod_pk = prod.pk if hasattr(prod, 'pk') else prod
                            Product.objects.filter(pk=prod_pk, created_by=user).update(price=p_val)
                    except Exception:
                        pass

            recalculated_total = sum(
                (self._vendor_payable({
                    'quantity': item.quantity,
                    'price': item.price,
                    'discount': item.discount,
                    'tax': item.tax,
                    'is_rcm': item.is_rcm,
                }, instance.is_reverse_charge) for item in instance.items.all()),
                Decimal('0'),
            )
            from billing.sync_service import DocumentSyncService
            raw_charges = validated_data.get('additional_charges', instance.additional_charges)
            is_tax_locked = getattr(self, '_tax_locked_unregistered', False)
            charges, _, _, charges_gross = DocumentSyncService.process_additional_charges(raw_charges, is_tax_locked=is_tax_locked)
            instance.additional_charges = charges
            instance.total_amount = recalculated_total + charges_gross
            instance.save(update_fields=['total_amount', 'additional_charges'])
            if instance.amount_paid > instance.total_amount:
                instance.amount_paid = instance.total_amount

            instance.refresh_payment_status(save=False)
            instance.save(update_fields=['total_amount', 'amount_paid', 'payment_status', 'additional_charges'])

        tenant_id = getattr(user, 'id', None)
        transaction.on_commit(lambda bill_id=instance.id: _rebuild_purchase_bill_ledger(bill_id))
        if tenant_id:
            try:
                from inventory.views import invalidate_tenant_catalog
                transaction.on_commit(lambda tid=tenant_id: invalidate_tenant_catalog(tid))
            except Exception:
                pass
        if items_data is not None:
            try:
                from billing.hsn_learn import learn_hsn_gst_from_item_dicts
                learn_hsn_gst_from_item_dicts(user, items_data)
            except Exception:
                pass
        
        return instance

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        from billing.gst_utils import (
            get_seller_state_code,
            get_purchase_supplier_state_code,
            calculate_item_tax_breakup,
        )
        tenant = getattr(instance, 'created_by', None)
        buyer = get_seller_state_code(tenant) if tenant else None
        supplier = get_purchase_supplier_state_code(instance, buyer)
        is_interstate = bool(buyer and supplier and buyer != supplier)

        taxable_total = Decimal('0.00')
        cgst_total = Decimal('0.00')
        sgst_total = Decimal('0.00')
        igst_total = Decimal('0.00')
        tax_total = Decimal('0.00')
        items_out = ret.get('items') or []
        for idx, item in enumerate(instance.items.all()):
            taxable, tax_amt, cgst, sgst, igst, tax_rate = calculate_item_tax_breakup(
                item, is_interstate=is_interstate
            )
            taxable_total += taxable
            cgst_total += cgst
            sgst_total += sgst
            igst_total += igst
            tax_total += tax_amt
            if idx < len(items_out) and isinstance(items_out[idx], dict):
                items_out[idx]['taxable_amount'] = str(taxable)
                items_out[idx]['tax_amount'] = str(tax_amt)
                items_out[idx]['cgst'] = str(cgst)
                items_out[idx]['sgst'] = str(sgst)
                items_out[idx]['igst'] = str(igst)
                items_out[idx]['tax_rate'] = str(tax_rate)
                items_out[idx]['tax_display'] = f"{tax_rate}%" if tax_rate <= Decimal('40') else str(tax_rate)

        ret['items'] = items_out
        ret['taxable_amount'] = str(taxable_total.quantize(Decimal('0.01')))
        ret['cgst'] = str(cgst_total.quantize(Decimal('0.01')))
        ret['sgst'] = str(sgst_total.quantize(Decimal('0.01')))
        ret['igst'] = str(igst_total.quantize(Decimal('0.01')))
        ret['tax_amount'] = str(tax_total.quantize(Decimal('0.01')))
        ret['is_interstate'] = is_interstate
        ret['subtotal'] = ret['taxable_amount']
        if not instance.vendor_gstin and ret.get('gst_treatment') in (None, '', 'registered'):
            ret['gst_treatment'] = 'unregistered'
        return ret

class SalesInvoiceItemSerializer(TenantScopedSerializerMixin, UQCQuantityMixin, serializers.ModelSerializer):
    tenant_field_map = {'product': 'created_by', 'batch': 'product__created_by'}
    id = serializers.UUIDField(required=False, allow_null=True)
    product = ProductField(required=False, allow_null=True)
    row_type = serializers.CharField(required=False, default='item')
    sort_order = serializers.IntegerField(required=False, default=0, min_value=0)
    product_detail = serializers.SerializerMethodField(read_only=True)
    remaining_qty = serializers.SerializerMethodField(read_only=True)
    hsn_sac_code = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    unit = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    quantity = serializers.DecimalField(max_digits=15, decimal_places=3, min_value=0, default=1)
    free_quantity = serializers.DecimalField(max_digits=15, decimal_places=3, min_value=0, required=False, default=0)

    def validate(self, data):
        if data.get('row_type') == 'note':
            return data
        qty = data.get('quantity', 0) or 0
        free_qty = data.get('free_quantity', 0) or 0
        if qty <= 0 and free_qty <= 0:
            raise serializers.ValidationError({'quantity': 'Quantity or Free Quantity must be greater than 0.'})

        # Shared HSN/SAC validation (same messages as product form)
        hsn_sac = data.get('hsn_sac_code')
        product = data.get('product')
        if not hsn_sac and product and getattr(product, 'hsn_sac_code', None):
            hsn_sac = product.hsn_sac_code
        request = self.context.get('request')
        user = request.user if request else None
        tenant = getattr(user, 'active_tenant', user) if user else None
        from billing.gst_utils import validate_hsn_sac_code
        try:
            data['hsn_sac_code'] = validate_hsn_sac_code(hsn_sac, tenant)
        except ValueError as e:
            raise serializers.ValidationError({'hsn_sac_code': str(e)})
        return data
    price = serializers.DecimalField(required=False, allow_null=True, max_digits=14, decimal_places=4, default=0)
    discount = serializers.DecimalField(required=False, allow_null=True, default=0, max_digits=8, decimal_places=2)
    tax = serializers.DecimalField(required=False, allow_null=True, default=0, max_digits=8, decimal_places=2)
    amount = serializers.DecimalField(required=False, allow_null=True, max_digits=12, decimal_places=2, default=0)
    batch = serializers.PrimaryKeyRelatedField(queryset=ProductBatch.objects.all(), required=False, allow_null=True)
    description = serializers.CharField(required=False, allow_blank=True, default='')
    source_item_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = SalesInvoiceItem
        fields = ['id', 'sort_order', 'row_type', 'product', 'product_detail', 'remaining_qty', 'description', 'hsn_sac_code', 'unit', 'quantity', 'free_quantity', 'price', 'discount', 'tax', 'amount', 'batch', 'source_item_id']

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['row_type'] = getattr(instance, 'row_type', 'item') or 'item'
        ret['product_description'] = instance.description or ((instance.product.description if instance.product else '') or '')
        ret['manufacturer'] = getattr(instance.product, 'manufacturer', '') or '' if instance.product else ''
        ret['internal_reference'] = getattr(instance.product, 'internal_reference', '') or '' if instance.product else ''
        ret['storage_condition'] = ''
        ret['remaining_qty'] = self.get_remaining_qty(instance)
        try:
            if instance.product and hasattr(instance.product, 'meta') and instance.product.meta:
                ret['storage_condition'] = instance.product.meta.storage_condition or ''
        except Exception:
            pass
        return ret

    def get_remaining_qty(self, obj):
        if getattr(obj, 'row_type', 'item') == 'note':
            return 0
        invoice = getattr(obj, 'sales_invoice', None)
        if not invoice or not getattr(obj, 'product_id', None):
            return obj.quantity or 0
        try:
            cache_key = f'_rem_returns_{invoice.id}'
            rem_map = self.context.get(cache_key) if isinstance(self.context, dict) else None
            if rem_map is None:
                from billing.gst_rules import remaining_invoice_returns
                rem_info = remaining_invoice_returns(invoice)
                rem_map = rem_info.get('remaining_qty', {})
                if isinstance(self.context, dict):
                    self.context[cache_key] = rem_map
            pid = str(obj.product_id)
            rem = rem_map.get(pid)
            if rem is not None:
                return max(0.0, float(rem))
            return float(obj.quantity or 0)
        except Exception:
            return float(obj.quantity or 0)

    def get_product_detail(self, obj):
        if not getattr(obj, 'product', None):
            return None
        detail = {
            "id": str(obj.product.id),
            "name": obj.product.name,
            "description": obj.product.description,
            "hsn_sac_code": obj.product.hsn_sac_code,
            "unit": obj.product.unit,
            "manufacturer": getattr(obj.product, 'manufacturer', '') or '',
            "internal_reference": getattr(obj.product, 'internal_reference', '') or '',
        }
        try:
            if hasattr(obj.product, 'meta') and obj.product.meta:
                detail['storage_condition'] = obj.product.meta.storage_condition or ''
                detail['temperature'] = obj.product.meta.temperature or ''
        except Exception:
            pass
        return detail

    def to_internal_value(self, data):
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
            data['amount'] = 0
            data['tax'] = 0
            data['discount'] = 0
            data['batch'] = None
            data['unit'] = ''
            data['hsn_sac_code'] = ''
            return super().to_internal_value(data)

        print("DEBUG SalesInvoiceItemSerializer: Processing data:", data)
        print("DEBUG SalesInvoiceItemSerializer: Product value:", product_value, type(product_value))
        
        if not product_value or not str(product_value).strip():
            error_msg = 'Product is required.'
            print("DEBUG SalesInvoiceItemSerializer: Error -", error_msg)
            raise serializers.ValidationError({'product': error_msg})
        
        # Get user from context
        request = self.context.get('request')
        print("DEBUG SalesInvoiceItemSerializer: Request context:", request)
        if not request or not hasattr(request, 'user'):
            error_msg = 'Authentication required.'
            print("DEBUG SalesInvoiceItemSerializer: Error -", error_msg)
            raise serializers.ValidationError({'product': error_msg})
        user = getattr(request.user, 'active_tenant', request.user)
        print("DEBUG SalesInvoiceItemSerializer: User:", user)
        can_auto_create_inventory = can_auto_create_inventory_product(user)

        try:
            # Try to find product by UUID first
            print("DEBUG SalesInvoiceItemSerializer: Trying to parse as UUID:", product_value)
            uuid_obj = uuid.UUID(str(product_value))
            print("DEBUG SalesInvoiceItemSerializer: Valid UUID, looking for product:", uuid_obj)
            try:
                product = Product.objects.get(id=uuid_obj, created_by=user)
                print("DEBUG SalesInvoiceItemSerializer: Found existing product by UUID:", product.name)
                # Update product fields if present in data
                # Only update master product catalog if explicitly requested by user
                sync_to_inventory = data.get('sync_to_inventory') or data.get('update_inventory') or False
                if sync_to_inventory:
                    updated = False
                    for field in ['hsn_sac_code', 'unit', 'tax']:
                        if field in data and data[field] is not None:
                            setattr(product, field, data[field])
                            updated = True
                    for field in ['manufacturer', 'internal_reference']:
                        if field in data and data[field] is not None and str(data[field]).strip():
                            setattr(product, field, str(data[field]).strip())
                            updated = True
                    # For sales invoice, price field is sale_price, not cost price
                    if 'price' in data and data['price'] is not None:
                        product.sale_price = data['price']
                        updated = True
                    product_name_input = data.get('product_name') or data.get('name')
                    if product_name_input and str(product_name_input).strip() and product.name != str(product_name_input).strip():
                        product.name = str(product_name_input).strip()
                        updated = True
                    if updated:
                        product.save()

                    storage_cond = data.get('storage_condition')
                    if storage_cond and str(storage_cond).strip():
                        try:
                            from inventory.models_sidecar import ProductMeta
                            p_meta, _ = ProductMeta.objects.get_or_create(product=product)
                            p_meta.storage_condition = str(storage_cond).strip()
                            p_meta.save()
                        except Exception:
                            pass
            except Product.DoesNotExist:
                error_msg = f'Product with UUID {uuid_obj} does not exist.'
                print("DEBUG SalesInvoiceItemSerializer: Error -", error_msg)
                raise serializers.ValidationError({'product': error_msg})
        except ValueError:
            # Not a UUID, try to find or create by name
            print("DEBUG SalesInvoiceItemSerializer: Not a UUID, treating as product name:", product_value)
            try:
                product = Product.objects.get(name=product_value, created_by=user)
                print("DEBUG SalesInvoiceItemSerializer: Found existing product by name:", product.name)
                # Update existing product fields if present in data
                updated = False
                for field in ['hsn_sac_code', 'unit', 'tax']:
                    if field in data and data[field] is not None:
                        setattr(product, field, data[field])
                        updated = True
                for field in ['manufacturer', 'internal_reference']:
                    if field in data and data[field] is not None and str(data[field]).strip():
                        setattr(product, field, str(data[field]).strip())
                        updated = True
                # For sales invoice, price field is sale_price, not cost price
                if 'price' in data and data['price'] is not None:
                    product.sale_price = data['price']
                    updated = True
                if updated:
                    print("DEBUG SalesInvoiceItemSerializer: Updating existing product fields")
                    product.save()

                storage_cond = data.get('storage_condition')
                if storage_cond and str(storage_cond).strip():
                    try:
                        from inventory.models_sidecar import ProductMeta
                        p_meta, _ = ProductMeta.objects.get_or_create(product=product)
                        p_meta.storage_condition = str(storage_cond).strip()
                        p_meta.save()
                    except Exception:
                        pass
            except Product.DoesNotExist:
                if not can_auto_create_inventory:
                    error_msg = 'Only Pro and above plans can create new inventory products from billing forms.'
                    print("DEBUG SalesInvoiceItemSerializer: Error -", error_msg)
                    raise serializers.ValidationError({'product': error_msg})
                # Validate HSN before product-create gate so missing HSN surfaces clearly
                from billing.gst_utils import validate_hsn_sac_code
                try:
                    hsn_preview = validate_hsn_sac_code(data.get('hsn_sac_code'), user)
                except ValueError as e:
                    raise serializers.ValidationError({'hsn_sac_code': str(e)})
                # Require explicit confirm — never silently create catalog products from bare names
                confirm_create = data.get('confirm_create_product') in (True, 'true', 'True', '1', 1)
                if not confirm_create:
                    raise serializers.ValidationError({
                        'product': (
                            f'Product "{product_value}" was not found. '
                            'Confirm catalog create (confirm_create_product=true) or pass a product UUID.'
                        )
                    })
                # Create new product (stock starts at 0; skip initial sale deduction)
                print("DEBUG SalesInvoiceItemSerializer: Creating new product:", product_value)
                try:
                    product = Product.objects.create(
                        name=product_value,
                        hsn_sac_code=hsn_preview,
                        unit=data.get('unit', 'pcs'),
                        sale_price=data.get('price', 0),
                        tax=data.get('tax', 0),
                        stock=0,
                        manufacturer=str(data.get('manufacturer', '') or '').strip() or None,
                        internal_reference=str(data.get('internal_reference', '') or '').strip() or None,
                        created_by=user,
                    )
                    try:
                        from inventory.models_sidecar import ProductMeta
                        p_meta, _ = ProductMeta.objects.get_or_create(product=product)
                        storage_cond = data.get('storage_condition')
                        if storage_cond and str(storage_cond).strip():
                            p_meta.storage_condition = str(storage_cond).strip()
                        tags = list(p_meta.tags or [])
                        if 'skip_initial_sale_stock' not in tags:
                            tags.append('skip_initial_sale_stock')
                        p_meta.tags = tags
                        p_meta.save()
                    except Exception:
                        pass
                    # Mark product as created during invoice flow so stock can be adjusted later
                    try:
                        setattr(product, '_created_from_invoice', True)
                    except Exception:
                        pass
                    print("DEBUG SalesInvoiceItemSerializer: New product created:", product.id)
                except Exception as e:
                    error_msg = f'Failed to create product: {str(e)}'
                    print("DEBUG SalesInvoiceItemSerializer: Error creating product -", error_msg)
                    raise serializers.ValidationError({'product': error_msg})
        except Exception as e:
            error_msg = f'Unexpected error processing product: {str(e)}'
            print("DEBUG SalesInvoiceItemSerializer: Unexpected error -", error_msg)
            raise serializers.ValidationError({'product': error_msg})
            
        data['product'] = product
        
        # Handle null values for discount and tax - convert to defaults
        if data.get('discount') is None:
            data['discount'] = 0
        if data.get('tax') is None:
            data['tax'] = 0
            
        # Clean empty batch value
        if data.get('batch') == '' or data.get('batch') == 'null' or data.get('batch') is None:
            data.pop('batch', None)

        # FEFO Logic: Auto-select batch if not provided
        if ('batch' not in data or not data.get('batch')) and product:
            print(f"DEBUG SalesInvoiceItemSerializer: No batch provided for {product.name}, attempting FEFO selection")
            from django.db.models import Q
            from django.utils import timezone
            today = timezone.localdate()
            # Find released, non-expired batch with earliest expiry that has stock > 0
            best_batch = (
                ProductBatch.objects.filter(
                    product=product,
                    is_active=True,
                    stock_points__quantity__gt=0,
                )
                .exclude(quality_status='quarantine')
                .filter(Q(expiry_date__isnull=True) | Q(expiry_date__gte=today))
                .order_by('expiry_date')
                .first()
            )
            
            if best_batch:
                print(f"DEBUG SalesInvoiceItemSerializer: FEFO selected batch {best_batch.batch_number} (Exp: {best_batch.expiry_date})")
                data['batch'] = best_batch.id
            else:
                 # Fallback: Try to find ANY released, non-expired active batch, even if stock is 0
                 print("DEBUG SalesInvoiceItemSerializer: No suitable batch found with stock. Checking any active batch.")
                 any_batch = (
                     ProductBatch.objects.filter(product=product, is_active=True)
                     .exclude(quality_status='quarantine')
                     .filter(Q(expiry_date__isnull=True) | Q(expiry_date__gte=today))
                     .order_by('expiry_date')
                     .first()
                 )
                 if any_batch:
                     data['batch'] = any_batch.id
                     print(f"DEBUG SalesInvoiceItemSerializer: Fallback selected batch {any_batch.batch_number}")
                 else:
                     data['batch'] = None

        print("DEBUG SalesInvoiceItemSerializer: Product processed successfully, calling super()")
        print("DEBUG SalesInvoiceItemSerializer: Final data before super():", data)
        try:
            result = super().to_internal_value(data)
            print("DEBUG SalesInvoiceItemSerializer: Super call successful")
            return result
        except serializers.ValidationError:
            raise
        except Exception as e:
            error_msg = f'Error in parent serializer validation: {str(e)}'
            print("DEBUG SalesInvoiceItemSerializer: Super call error -", error_msg)
            raise serializers.ValidationError({'non_field_errors': [error_msg]})

class SalesInvoiceListSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    """Lean serializer for SalesInvoice list views: avoids nested items and N+1 queries."""
    created_by = serializers.PrimaryKeyRelatedField(read_only=True)
    customer_details = serializers.SerializerMethodField(read_only=True)
    tax_type = serializers.SerializerMethodField(read_only=True)
    display_number = serializers.SerializerMethodField(read_only=True)
    item_count = serializers.IntegerField(read_only=True, default=0)
    untaxed_amount = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True, default=Decimal('0.00'))

    class Meta:
        model = SalesInvoice
        fields = [
            'id', 'customer_name', 'customer_details', 'customer_address',
            'invoice_number', 'display_number', 'invoice_date', 'due_date',
            'po_number', 'po_date', 'challan_number', 'challan_date',
            'delivery_address', 'place_of_supply', 'gst_treatment',
            'journal', 'warehouse', 'status', 'total_amount', 'untaxed_amount',
            'amount_paid', 'payment_status', 'round_off', 'additional_charges',
            'is_reverse_charge', 'created_by', 'created_at', 'tax_type', 'item_count',
        ]

    def get_customer_details(self, instance):
        customer = getattr(instance, 'customer', None)
        if not customer:
            return None
        return {
            'id': str(customer.id) if getattr(customer, 'id', None) else None,
            'name': getattr(customer, 'name', None),
            'email': getattr(customer, 'email', None),
            'phone': getattr(customer, 'phone', None),
            'address': getattr(customer, 'address', None),
            'gstin': getattr(customer, 'gstin', None),
            'state': getattr(customer, 'state', None),
        }

    def get_tax_type(self, instance):
        from billing.gst_utils import get_seller_state_code, get_pos_state_code
        seller_state_code = get_seller_state_code(instance.created_by)
        pos = instance.place_of_supply
        if not pos and instance.customer:
            pos = getattr(instance.customer, 'state', None)
        pos_code = get_pos_state_code(pos, fallback_state=seller_state_code)
        return 'igst' if seller_state_code != pos_code else 'cgst_sgst'

    def get_display_number(self, instance):
        from billing.sequence_service import display_document_number
        return display_document_number(instance.invoice_number)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        customer = getattr(instance, 'customer', None)
        cust_id = (
            str(customer.id) if customer and getattr(customer, 'id', None)
            else (str(instance.customer_id) if getattr(instance, 'customer_id', None) else None)
        )
        data['customer'] = cust_id
        data['customer_id'] = cust_id
        data['customer_email'] = getattr(customer, 'email', None) if customer else None
        data['customer_phone'] = getattr(customer, 'phone', None) if customer else None
        data['customer_address'] = getattr(instance, 'customer_address', None) or (getattr(customer, 'address', None) if customer else None)
        data['customer_gstin'] = getattr(customer, 'gstin', None) if customer else None
        data['additional_charges'] = getattr(instance, 'additional_charges', []) or []
        return data


class SalesInvoiceSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    items = SalesInvoiceItemSerializer(many=True, required=False)
    created_by = serializers.PrimaryKeyRelatedField(read_only=True)
    customer_details = serializers.SerializerMethodField(read_only=True)
    tax_type = serializers.SerializerMethodField(read_only=True)
    customer_name = serializers.CharField(required=False, allow_blank=True)  # Name to display, optional for draft
    status = serializers.CharField(required=False, default='final')
    customer_email = serializers.EmailField(write_only=True, required=False)
    customer_phone = serializers.CharField(write_only=True, required=False)
    customer_address = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    invoice_number = serializers.CharField(max_length=100, required=False, allow_blank=True)
    invoice_date = serializers.DateField(required=False, allow_null=True)
    total_amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    # UAT P1 item 4: round_off is computed by the server (round half up to the rupee); a value sent
    # by the client only signals "round" (non-zero) or "don't round" (zero).
    round_off = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    apply_round_off = serializers.BooleanField(required=False, allow_null=True, write_only=True)
    meta = TransactionMetaSerializer(required=False)
    bank_account_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    template_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    delivery_challans = serializers.SerializerMethodField(read_only=True)
    has_linked_challans = serializers.SerializerMethodField(read_only=True)
    challan_item_totals = serializers.SerializerMethodField(read_only=True)
    confirm_challan_stock_adjustment = serializers.BooleanField(required=False, default=False, write_only=True)

    class Meta:
        model = SalesInvoice
        # Exclude 'customer' from fields to avoid UUID validation issues
        fields = ['id', 'customer_name', 'customer_details', 'customer_email', 'customer_phone', 'customer_address', 
                  'invoice_number', 'invoice_date', 'due_date', 'po_number', 'po_date', 'challan_number', 'challan_date', 'delivery_challans', 'has_linked_challans', 'challan_item_totals', 'confirm_challan_stock_adjustment', 'delivery_address', 'place_of_supply', 'gst_treatment',
                  'journal', 'warehouse', 'status', 'total_amount', 'amount_paid', 'payment_status', 'round_off', 'apply_round_off', 'additional_charges', 'is_reverse_charge', 'created_by', 'created_at', 'items', 'meta', 'tax_type', 'bank_account_id', 'template_id']

    def get_customer_details(self, instance):
        customer = getattr(instance, 'customer', None)
        if not customer:
            return None

        return {
            'id': str(customer.id) if getattr(customer, 'id', None) else None,
            'name': getattr(customer, 'name', None),
            'email': getattr(customer, 'email', None),
            'phone': getattr(customer, 'phone', None),
            'address': getattr(customer, 'address', None),
            'gstin': getattr(customer, 'gstin', None),
            'state': getattr(customer, 'state', None),
        }

    def get_tax_type(self, instance):
        """
        Returns 'igst' if inter-state, 'cgst_sgst' if intra-state.
        CA AUDIT: Extract seller state code from seller GSTIN first 2 digits,
        and compare with place of supply.
        """
        from billing.gst_utils import get_seller_state_code, get_pos_state_code
        seller_state_code = get_seller_state_code(instance.created_by)
        pos = instance.place_of_supply
        if not pos and instance.customer:
            pos = getattr(instance.customer, 'state', None)
        pos_code = get_pos_state_code(pos, fallback_state=seller_state_code)
        return 'igst' if seller_state_code != pos_code else 'cgst_sgst'

    def get_delivery_challans(self, instance):
        related_manager = getattr(instance, 'source_delivery_challans', None)
        related = list(related_manager.all()) if related_manager is not None else []
        if related:
            return [
                {
                    'challan_number': c.challan_number,
                    'challan_date': c.date.isoformat() if getattr(c, 'date', None) else None,
                }
                for c in related
                if getattr(c, 'challan_number', None)
            ]
        meta = getattr(instance, 'meta', None)
        linked = getattr(meta, 'linked_challans', None) or []
        if isinstance(linked, list) and linked:
            return linked
        numbers = [n.strip() for n in str(getattr(instance, 'challan_number', '') or '').split(',') if n.strip()]
        if not numbers:
            return []
        single_date = instance.challan_date.isoformat() if getattr(instance, 'challan_date', None) else None
        return [{'challan_number': n, 'challan_date': single_date} for n in numbers]

    def get_has_linked_challans(self, instance):
        if getattr(instance, 'is_challan_converted', False):
            return True
        related_manager = getattr(instance, 'source_delivery_challans', None)
        if related_manager is None:
            return False
        # Use .all() instead of .exists() so Django reuses the prefetch_related cache
        return len(list(related_manager.all())) > 0

    def get_challan_item_totals(self, instance):
        if not self.get_has_linked_challans(instance):
            return {}
        from billing.sync_service import DocumentSyncService
        raw = DocumentSyncService.get_challan_item_totals(instance)
        return {
            pid: {
                'product_id': info['product_id'],
                'product_name': info['product_name'],
                'quantity': float(info['quantity']),
            }
            for pid, info in raw.items()
        }

    def to_representation(self, instance):
        data = super().to_representation(instance)
        customer = getattr(instance, 'customer', None)
        cust_id = str(customer.id) if customer and getattr(customer, 'id', None) else (str(instance.customer_id) if getattr(instance, 'customer_id', None) else None)
        data['customer'] = cust_id
        data['customer_id'] = cust_id
        data['customer_email'] = getattr(customer, 'email', None) if customer else data.get('customer_email')
        data['customer_phone'] = getattr(customer, 'phone', None) if customer else data.get('customer_phone')
        data['customer_address'] = getattr(instance, 'customer_address', None) or (getattr(customer, 'address', None) if customer else data.get('customer_address'))
        data['customer_gstin'] = getattr(customer, 'gstin', None) if customer else data.get('customer_gstin')
        from billing.sequence_service import display_document_number
        data['display_number'] = display_document_number(instance.invoice_number)
        data['bank_account_id'] = getattr(getattr(instance, 'meta', None), 'bank_account_id', None)
        data['template_id'] = getattr(getattr(instance, 'meta', None), 'template_id', None)
        data['additional_charges'] = getattr(instance, 'additional_charges', []) or []
        try:
            from billing.gst_rules import invoice_pos_decision
            _c, warn, _e = invoice_pos_decision(customer, instance.place_of_supply, list(instance.items.all()))
            data['pos_warning'] = warn
        except Exception:
            data['pos_warning'] = None
        return data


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

    def validate(self, data):
        """
        Check for Credit Limit violations.
        """
        request = self.context.get('request')
        user = getattr(request.user, 'active_tenant', request.user) if request else None
        
        # We need to resolve the customer to check their limit
        # Use the customer object resolved in to_internal_value
        customer = getattr(self, '_customer_obj', None)
        
        # Fallback: Try to resolve by email if _customer_obj is missing but email is in data
        # (This happens if to_internal_value didn't run or didn't find it, but we shouldn't rely on it)
        if not customer:
             customer_email = data.get('customer_email')
             if customer_email and user:
                 try:
                     customer = Customer.objects.get(email=customer_email, created_by=user)
                 except Customer.DoesNotExist:
                     pass

        total_amount = data.get('total_amount', getattr(self.instance, 'total_amount', 0))
        items = data.get('items')
        # UAT P1 item 13 rework (Rudra CA): Composition / Not registered companies can't charge
        # GST (s.10 / s.32): lock every line's tax at 0.
        from billing import gst_status as _gs
        _req_user = getattr(self.context.get('request'), 'user', None)
        if _req_user is not None and _gs.tax_locked(_req_user):
            for _it in (items or []):
                if (_it.get('row_type') or 'item') != 'note' and Decimal(str(_it.get('tax', 0) or 0)) != 0:
                    _it['tax'] = Decimal('0.00')
        if items:
            total_amount = sum(
                (self._calculate_line_gross(item) for item in items),
                Decimal('0.00')
            )

        if self.instance and self.instance.payment_status in ['partial_paid', 'paid']:
            immutable_fields = ['invoice_number', 'invoice_date', 'customer_name', 'place_of_supply']
            immutable_errors = {}
            for field in immutable_fields:
                if field not in data:
                    continue
                new_val = data[field]
                old_val = getattr(self.instance, field)
                if field == 'customer_name' and (not old_val or not str(old_val).strip()) and self.instance.customer:
                    old_val = self.instance.customer.name
                new_str = str(new_val).strip() if new_val is not None else ""
                old_str = str(old_val).strip() if old_val is not None else ""
                if new_str != old_str:
                    immutable_errors[field] = f'{field} cannot be changed after payment has been recorded.'
            if immutable_errors:
                raise serializers.ValidationError(immutable_errors)
        
        # Rule 46 checks apply to Regular companies only (UAT P1 #13 rework).
        _rule46_on = _req_user is None or _gs.rule46_applies(_req_user)

        # UAT P1 item 13 (Rudra CA): Rule 46 essentials on a final invoice.
        _status = data.get('status', getattr(self.instance, 'status', 'final'))
        if _rule46_on and _status == 'final' and (items is not None or not self.instance):
            from billing.rule46 import rule46_errors
            from billing.sync_service import DocumentSyncService
            _init = getattr(self, 'initial_data', {}) or {}
            _cust = customer or getattr(self.instance, 'customer', None)
            _rows = items if items is not None else []
            _taxable = sum((DocumentSyncService.calculate_line_amount(
                it.get('quantity', 0), it.get('price', 0), it.get('discount', 0), it.get('tax', 0))
                for it in _rows if (it.get('row_type') or 'item') != 'note'), Decimal('0.00'))
            r46 = rule46_errors(
                invoice_number=data.get('invoice_number', getattr(self.instance, 'invoice_number', None)),
                invoice_date=data.get('invoice_date', getattr(self.instance, 'invoice_date', None)),
                customer_name=(data.get('customer_name') or getattr(self.instance, 'customer_name', None)
                               or getattr(_cust, 'name', None)),
                customer_address=(_init.get('customer_address') or getattr(self.instance, 'customer_address', None)
                                  or getattr(_cust, 'address', None)),
                customer_gstin=_init.get('customer_gstin') or getattr(_cust, 'gstin', None),
                items=_rows, taxable_total=_taxable)
            if r46:
                raise serializers.ValidationError(r46)

        # Rudra CA POS rules (s.10/s.12 IGST Act): block mismatched POS for services / bill-to-ship-to.
        if 'place_of_supply' in data or not self.instance:
            from billing.gst_rules import invoice_pos_decision
            init = getattr(self, 'initial_data', {}) or {}
            btst = str(init.get('bill_to_ship_to', '')).strip().lower() in ('1', 'true', 'yes', 'on')
            pos_items = items if items is not None else (list(self.instance.items.all()) if self.instance else [])
            _code, _warn, pos_error = invoice_pos_decision(
                customer or getattr(self.instance, 'customer', None), data.get('place_of_supply'), pos_items,
                bill_to_ship_to=btst, customer_gstin=init.get('customer_gstin', ''))
            if pos_error:
                raise serializers.ValidationError({'place_of_supply': pos_error})

        if customer:
            if not customer.allow_credit:
                # Check current balance (Owes us positive) + New Bill delta
                old_amount = Decimal('0.00')
                if self.instance and self.instance.status == 'final' and self.instance.customer_id == customer.id:
                    old_amount = Decimal(str(self.instance.total_amount or 0))

                new_balance = customer.current_balance - old_amount + total_amount
                
                # Debug print
                print(f"DEBUG Credit Check: Customer={customer.name}, Bal={customer.current_balance}, OldInvTotal={old_amount}, Limit={customer.credit_limit}, New={new_balance}")
                
                if new_balance > customer.credit_limit:
                    raise serializers.ValidationError(
                        f"Credit Limit Exceeded! Current Balance: {customer.current_balance}, Limit: {customer.credit_limit}. "
                        f"This invoice would take balance to {new_balance}."
                    )

        # Store-level RBAC: ensure staff can only bill from their assigned warehouse/store
        wh = data.get('warehouse', getattr(self.instance, 'warehouse', None))
        if _req_user is not None and wh:
            from users.warehouse_access import user_can_access_warehouse
            wh_id = wh.id if hasattr(wh, 'id') else wh
            if not user_can_access_warehouse(_req_user, wh_id):
                raise serializers.ValidationError({
                    'warehouse': 'You are not authorized to bill from this warehouse/store.'
                })

        # Pharma safety guards: block quarantined and expired batches on finalized invoices
        if _status != 'draft' and items:
            from django.utils import timezone
            init_data = getattr(self, 'initial_data', {}) or {}
            allow_expired = str(init_data.get('allow_expired_batch', '')).strip().lower() in ('1', 'true', 'yes', 'on')
            ref_date = data.get('invoice_date') or getattr(self.instance, 'invoice_date', None) or timezone.localdate()
            batch_errors = []
            for it in items:
                if (it.get('row_type') or 'item') == 'note':
                    continue
                batch_obj = it.get('batch')
                if not batch_obj:
                    continue
                if getattr(batch_obj, 'quality_status', 'released') == 'quarantine':
                    batch_errors.append(
                        f"{batch_obj.product.name} (Batch {batch_obj.batch_number}): batch is in quarantine and cannot be billed."
                    )
                elif not allow_expired and getattr(batch_obj, 'expiry_date', None) and batch_obj.expiry_date < ref_date:
                    batch_errors.append(
                        f"{batch_obj.product.name} (Batch {batch_obj.batch_number}): expired on {batch_obj.expiry_date.isoformat()} and cannot be billed."
                    )
            if batch_errors:
                raise serializers.ValidationError({'items': batch_errors})
        return data

    def to_internal_value(self, data):
        print("DEBUG SalesInvoiceSerializer: Processing data:", data)
        if hasattr(data, 'copy'):
            data = data.copy()
        
        # Prevent floating-point overflow for max_digits=12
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
        
        # Handle legacy 'customer' field for backward compatibility
        if 'customer' in data and 'customer_name' not in data:
            data['customer_name'] = data['customer']
        
        status_value = data.get('status', getattr(self.instance, 'status', 'final'))
        customer_name = data.get('customer_name')
        if self.instance and (not customer_name or not str(customer_name).strip()):
            related_customer = getattr(self.instance, 'customer', None)
            if related_customer and related_customer.name:
                customer_name = related_customer.name
        if self.instance and (not customer_name or not str(customer_name).strip()):
            customer_name = self.instance.customer_name or ''
        customer_name = customer_name or ''
        customer_email = data.get('customer_email', '')
        customer_phone = data.get('customer_phone', '')
        customer_address = data.get('customer_address', '')
        customer_gstin = data.get('customer_gstin', '')
        if customer_gstin:
            from billing.gst_utils import validate_gstin_format, GSTIN_INVALID_MSG
            try:
                _legacy = [getattr(self.instance, 'customer_gstin', None),
                           getattr(data.get('customer'), 'gstin', None)]
                customer_gstin = validate_gstin_format(customer_gstin, legacy=_legacy)
                data['customer_gstin'] = customer_gstin
            except ValueError as exc:
                raise serializers.ValidationError({
                    'customer_gstin': str(exc) or GSTIN_INVALID_MSG
                })
        
        print("DEBUG SalesInvoiceSerializer: Customer name:", customer_name)
        print("DEBUG SalesInvoiceSerializer: Customer email:", customer_email)
        
        if not customer_name.strip() and status_value != 'draft':
            error_msg = 'Please select a customer'
            print("DEBUG SalesInvoiceSerializer: Error -", error_msg)
            raise serializers.ValidationError({'customer_name': [error_msg]})
        
        # Get user from context
        request = self.context.get('request')
        if not request or not hasattr(request, 'user'):
            error_msg = 'Authentication required.'
            print("DEBUG SalesInvoiceSerializer: Error -", error_msg)
            raise serializers.ValidationError({'customer_name': error_msg})
        user = getattr(request.user, 'active_tenant', request.user)
        print("DEBUG SalesInvoiceSerializer: User:", user)

        from .models_sidecar import PartyMeta
        # Link an existing Customer (GSTIN -> Email -> Name), or auto-create globally.
        customer_obj = None
        if customer_gstin and str(customer_gstin).strip():
            customer_obj = Customer.objects.filter(gstin__iexact=str(customer_gstin).strip(), created_by=user).first()

        if not customer_obj and customer_email and str(customer_email).strip():
            print("DEBUG SalesInvoiceSerializer: Email provided, matching existing customer")
            customer_obj = Customer.objects.filter(email__iexact=customer_email.strip(), created_by=user).first()
            if customer_obj:
                print("DEBUG SalesInvoiceSerializer: Found existing customer by email:", customer_obj.name)

        if not customer_obj and customer_name and customer_name.strip():
            print("DEBUG SalesInvoiceSerializer: Matching customer by name")
            customer_obj = Customer.objects.filter(name__iexact=customer_name.strip(), created_by=user).first()
            if customer_obj:
                print("DEBUG SalesInvoiceSerializer: Found existing customer by name:", customer_obj.name)

        if customer_obj:
            updated = False
            if customer_name and customer_obj.name != customer_name:
                customer_obj.name = customer_name
                updated = True
            if customer_phone and customer_phone != customer_obj.phone:
                customer_obj.phone = customer_phone
                updated = True
            if customer_address and customer_address != customer_obj.address:
                customer_obj.address = customer_address
                updated = True
            if customer_gstin and customer_gstin != customer_obj.gstin:
                customer_obj.gstin = customer_gstin
                updated = True
            if not customer_obj.state and customer_gstin and len(customer_gstin) >= 2:
                st = normalize_indian_state_choice(customer_gstin[:2])
                if st:
                    customer_obj.state = st
                    updated = True
            elif not customer_obj.state and data.get('place_of_supply'):
                customer_obj.state = normalize_indian_state_choice(data.get('place_of_supply'))
                updated = True
            if updated:
                customer_obj.save()
                print("DEBUG SalesInvoiceSerializer: Updated customer details")
            PartyMeta.objects.get_or_create(customer=customer_obj)
        elif customer_name and customer_name.strip():
            derived_state = None
            if customer_gstin and len(customer_gstin) >= 2:
                derived_state = normalize_indian_state_choice(customer_gstin[:2])
            elif data.get('place_of_supply'):
                derived_state = normalize_indian_state_choice(data.get('place_of_supply'))

            customer_obj = Customer.objects.create(
                name=customer_name.strip(),
                email=customer_email or None,
                phone=customer_phone or None,
                address=customer_address or None,
                gstin=customer_gstin or None,
                state=derived_state,
                created_by=user,
            )
            PartyMeta.objects.get_or_create(customer=customer_obj)
            print("DEBUG SalesInvoiceSerializer: Auto-created global customer:", customer_obj.name)
        else:
            print("DEBUG SalesInvoiceSerializer: No saved customer match; storing name on document only")

        if not customer_address:
            if self.instance and getattr(self.instance, 'customer_address', None):
                customer_address = self.instance.customer_address or ''
            elif customer_obj:
                customer_address = customer_obj.address or ''
            
        # Store customer object separately - don't pass to parent validation
        self._customer_obj = customer_obj  # Store for use in create method
        
        # Remove customer fields that aren't in Meta.fields
        temp_data = data.copy()
        temp_data['customer_name'] = customer_name
        temp_data['customer_address'] = customer_address
        if 'place_of_supply' in temp_data:
            temp_data['place_of_supply'] = normalize_indian_state_choice(temp_data.get('place_of_supply'))
        temp_data.pop('customer_email', None)
        temp_data.pop('customer_phone', None) 
        # Don't set customer field since it's not in Meta.fields anymore
        
        print("DEBUG SalesInvoiceSerializer: Customer processing completed, calling super()")
        try:
            result = super().to_internal_value(temp_data)
            print("DEBUG SalesInvoiceSerializer: Super call successful")
            return result
        except serializers.ValidationError:
            raise
        except Exception as e:
            error_msg = f'Error in parent serializer validation: {str(e)}'
            print("DEBUG SalesInvoiceSerializer: Super call error -", error_msg)
            raise serializers.ValidationError({'non_field_errors': [error_msg]})

    def create(self, validated_data):
        print("DEBUG SalesInvoiceSerializer: Creating sales invoice with data:", validated_data)
        items_data = validated_data.pop('items')
        meta_data = validated_data.pop('meta', None)
        bank_account_id = validated_data.pop('bank_account_id', None)
        template_id = validated_data.pop('template_id', None)
        provided_total_amount = validated_data.pop('total_amount', None)
        _apply_round_off = validated_data.pop('apply_round_off', None)
        _client_round_off = validated_data.pop('round_off', None)
        validated_data.pop('confirm_challan_stock_adjustment', None)
        print("DEBUG SalesInvoiceSerializer: Items data:", items_data)

        recalculated_total = sum(
            (self._calculate_line_gross(item) for item in items_data),
            Decimal('0.00')
        ) if items_data else Decimal(str(provided_total_amount or '0.00'))
        validated_data['total_amount'] = recalculated_total
        
        # Add the customer object that we stored earlier
        customer_obj = getattr(self, '_customer_obj', None)
        validated_data['customer'] = customer_obj
        print("DEBUG SalesInvoiceSerializer: Added customer object:", customer_obj)
        
        # Smart Tax: Auto-set Place of Supply if not provided
        if not validated_data.get('place_of_supply') and customer_obj and customer_obj.state:
            validated_data['place_of_supply'] = customer_obj.state
            print(f"DEBUG SalesInvoiceSerializer: Auto-set POS to {customer_obj.state}")
            
        try:
            sales_invoice = SalesInvoice.objects.create(**validated_data)
            print("DEBUG SalesInvoiceSerializer: Sales invoice created:", sales_invoice.id)
            
            # Feature 59: Evaluate Schemes (BOGO and promotional offers)
            bonus_items = []
            if items_data:
                try:
                    from billing.scheme_service import evaluate_schemes_for_items
                    scheme_res = evaluate_schemes_for_items(
                        tenant=sales_invoice.created_by,
                        items=items_data,
                        evaluation_date=sales_invoice.invoice_date or timezone.now().date()
                    )
                    items_data = scheme_res.get('items', items_data)
                    bonus_items = scheme_res.get('additional_free_items', [])
                except Exception as e:
                    print(f"DEBUG SalesInvoiceSerializer: Scheme evaluation exception: {e}")

            for i, item_data in enumerate(items_data):
                item_data.pop('applied_scheme', None)
                item_data.pop('product_detail', None)
                item_data.pop('is_scheme_bonus', None)
                item_data.pop('id', None)
                item_data['sort_order'] = i
                item_data['amount'] = self._calculate_line_amount(item_data)
                print(f"DEBUG SalesInvoiceSerializer: Creating item {i+1}:", item_data)
                SalesInvoiceItem.objects.create(sales_invoice=sales_invoice, **item_data)
                print(f"DEBUG SalesInvoiceSerializer: Item {i+1} created successfully")

            for j, bonus_item in enumerate(bonus_items):
                bonus_product = bonus_item.get('product')
                if bonus_product:
                    SalesInvoiceItem.objects.create(
                        sales_invoice=sales_invoice,
                        product=bonus_product,
                        quantity=bonus_item.get('quantity', 0),
                        free_quantity=bonus_item.get('free_quantity', 0),
                        unit=bonus_item.get('unit') or 'pcs',
                        price=bonus_item.get('price', Decimal('0.00')),
                        discount=bonus_item.get('discount', Decimal('0.00')),
                        tax=bonus_item.get('tax', Decimal('0.00')),
                        amount=Decimal('0.00'),
                        sort_order=len(items_data) + j,
                    )

            print("DEBUG SalesInvoiceSerializer: All items created successfully")

            from billing.round_off import compute_round_off, resolve_apply_round_off
            from billing.sync_service import DocumentSyncService
            charges, _, _, charges_gross = DocumentSyncService.process_additional_charges(
                sales_invoice.additional_charges
            )
            sales_invoice.additional_charges = charges
            unrounded_total = sum(
                (
                    DocumentSyncService.calculate_line_gross(
                        item.quantity, item.price, item.discount, item.tax
                    )
                    for item in sales_invoice.items.all()
                    if getattr(item, 'row_type', 'item') != 'note'
                ),
                Decimal('0'),
            ) + charges_gross
            recalculated_total, round_off = compute_round_off(
                unrounded_total,
                resolve_apply_round_off(sales_invoice.created_by, _apply_round_off, _client_round_off))
            sales_invoice.total_amount = recalculated_total
            sales_invoice.round_off = round_off
            if sales_invoice.amount_paid > sales_invoice.total_amount:
                sales_invoice.amount_paid = sales_invoice.total_amount
            sales_invoice.refresh_payment_status(save=False)
            sales_invoice.save(update_fields=['total_amount', 'amount_paid', 'payment_status', 'round_off', 'additional_charges'])
            
            # Create Transaction Meta
            meta_dict = dict(meta_data or {})
            if bank_account_id:
                meta_dict['bank_account_id'] = bank_account_id
            if template_id:
                meta_dict['template_id'] = template_id
            if meta_dict:
                TransactionMeta.objects.create(invoice=sales_invoice, **meta_dict)
            else:
                TransactionMeta.objects.create(invoice=sales_invoice)
                
            # Feature 28: Loyalty Points Accrual (1 Point per ₹100)
            if customer_obj and hasattr(customer_obj, 'meta'):
                try:
                    points_earned = int(sales_invoice.total_amount / 100)
                    if points_earned > 0:
                        customer_obj.meta.loyalty_points += points_earned
                        customer_obj.meta.save()
                        print(f"DEBUG: Accrued {points_earned} loyalty points for {customer_obj.name}")
                except Exception as e:
                     print(f"DEBUG: Failed to accrue loyalty points: {e}")

            if sales_invoice.status == 'final' and sales_invoice.customer_id:
                Customer.objects.filter(pk=sales_invoice.customer_id).update(
                    current_balance=F('current_balance') + sales_invoice.total_amount
                )

            try:
                from billing.hsn_learn import learn_hsn_gst_from_item_dicts
                learn_hsn_gst_from_item_dicts(sales_invoice.created_by, items_data)
            except Exception:
                pass

            transaction.on_commit(lambda invoice_id=sales_invoice.id: _rebuild_sales_invoice_ledger(invoice_id))
            return sales_invoice
        except Exception as e:
            print("DEBUG SalesInvoiceSerializer: Error in create method:", str(e))
            import traceback
            traceback.print_exc()
            raise

    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        validated_data.pop('total_amount', None)
        meta_data = validated_data.pop('meta', None)
        bank_account_id = validated_data.pop('bank_account_id', None)
        template_id = validated_data.pop('template_id', None)
        _apply_round_off = validated_data.pop('apply_round_off', None)
        _client_round_off = validated_data.pop('round_off', None)
        _confirm_challan_stock = bool(validated_data.pop('confirm_challan_stock_adjustment', False))
        _previous_round_off = instance.round_off
        old_customer_id = instance.customer_id
        old_status = instance.status
        old_place_of_supply = instance.place_of_supply
        old_total_amount = Decimal(str(instance.total_amount or 0))
        resolved_customer = getattr(self, '_customer_obj', None)

        if 'additional_charges' in validated_data:
            from billing.sync_service import DocumentSyncService
            charges, _, _, _ = DocumentSyncService.process_additional_charges(validated_data['additional_charges'])
            validated_data['additional_charges'] = charges
        
        # Check draft-to-final promotion — keep a live unique number
        new_status = validated_data.get('status', old_status)
        is_draft_to_final = (
            old_status == 'draft'
            or (instance.invoice_number and str(instance.invoice_number).startswith('DFT-'))
        ) and new_status == 'final'
        if is_draft_to_final:
            from billing.sequence_service import assign_document_number, DuplicateDocumentNumber
            candidate = validated_data.get('invoice_number') or instance.invoice_number
            try:
                instance.invoice_number = assign_document_number(
                    instance.created_by,
                    'sales_invoice',
                    candidate,
                    status=new_status,
                    exclude_pk=instance.pk,
                    on_collision='allocate',
                    require_placeholder=True,
                )
            except DuplicateDocumentNumber as exc:
                _raise_number_conflict(exc)
            validated_data.pop('invoice_number', None)

        # Update the sales invoice fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        if hasattr(self, '_customer_obj'):
            instance.customer = resolved_customer
        instance.save()

        # Draft creation skipped stock; apply it once status is final, before item sync deltas
        if is_draft_to_final:
            from billing.signals import apply_sale_stock_for_invoice
            apply_sale_stock_for_invoice(instance)

        # Keep linked payments in sync when invoice customer changes.
        if old_customer_id != instance.customer_id and instance.customer_id:
            linked_payments = Payment.objects.filter(invoice=instance)
            total_paid = linked_payments.aggregate(total=Sum('amount'))['total'] or Decimal('0')

            if old_customer_id and total_paid > 0:
                Customer.objects.filter(pk=old_customer_id).update(
                    current_balance=F('current_balance') + total_paid
                )
            if total_paid > 0:
                Customer.objects.filter(pk=instance.customer_id).update(
                    current_balance=F('current_balance') - total_paid
                )

            linked_payments.update(customer=instance.customer)
            try:
                from ledger.models import GeneralLedgerEntry
                GeneralLedgerEntry.objects.filter(sales_invoice=instance).update(customer=instance.customer)
            except Exception:
                pass

        # Sync items and propagate bidirectionally only if items are explicitly provided
        if items_data is not None:
            bonus_items = []
            try:
                from billing.scheme_service import evaluate_schemes_for_items
                scheme_res = evaluate_schemes_for_items(
                    tenant=instance.created_by,
                    items=items_data,
                    evaluation_date=instance.invoice_date or timezone.now().date()
                )
                items_data = scheme_res.get('items', items_data)
                bonus_items = scheme_res.get('additional_free_items', [])
            except Exception as e:
                print(f"DEBUG SalesInvoiceSerializer: Scheme evaluation exception on update: {e}")

            all_items_to_sync = list(items_data)
            for bonus_item in bonus_items:
                if bonus_item.get('product'):
                    all_items_to_sync.append({
                        'product': bonus_item.get('product'),
                        'quantity': bonus_item.get('quantity', 0),
                        'free_quantity': bonus_item.get('free_quantity', 0),
                        'unit': bonus_item.get('unit') or 'pcs',
                        'price': Decimal('0.00'),
                        'discount': Decimal('0.00'),
                        'tax': Decimal('0.00'),
                        'amount': Decimal('0.00'),
                    })

            from billing.sync_service import DocumentSyncService
            if getattr(instance, 'is_challan_converted', False) or instance.source_delivery_challans.exists():
                DocumentSyncService.reconcile_challan_invoice_stock(
                    instance,
                    incoming_items=all_items_to_sync,
                    confirm_stock_reduction=_confirm_challan_stock,
                    dry_run=True,
                )
            DocumentSyncService.sync_document_items(instance, all_items_to_sync, user=instance.created_by)
            if getattr(instance, 'is_challan_converted', False) or instance.source_delivery_challans.exists():
                DocumentSyncService.reconcile_challan_invoice_stock(
                    instance,
                    confirm_stock_reduction=_confirm_challan_stock,
                    dry_run=False,
                )

            from billing.round_off import compute_round_off, resolve_apply_round_off
            instance.round_off = Decimal('0.00')
            DocumentSyncService.recalculate_document_total(instance)
            instance.total_amount, instance.round_off = compute_round_off(
                instance.total_amount,
                resolve_apply_round_off(instance.created_by, _apply_round_off, _client_round_off,
                                        _previous_round_off))

            if instance.amount_paid > instance.total_amount:
                instance.amount_paid = instance.total_amount

            instance.refresh_payment_status(save=False)
            instance.save(update_fields=['total_amount', 'amount_paid', 'payment_status', 'round_off'])
        
        if meta_data or bank_account_id is not None or template_id is not None:
            meta, created = TransactionMeta.objects.get_or_create(invoice=instance)
            if bank_account_id is not None:
                meta.bank_account_id = bank_account_id
            if template_id is not None:
                meta.template_id = template_id
            if meta_data:
                for attr, value in meta_data.items():
                    setattr(meta, attr, value)
            meta.save()
            instance.meta = meta

        new_total_amount = Decimal(str(instance.total_amount or 0))
        new_status = instance.status

        if old_customer_id != instance.customer_id:
            if old_status == 'final' and old_customer_id:
                Customer.objects.filter(pk=old_customer_id).update(
                    current_balance=F('current_balance') - old_total_amount
                )
            if new_status == 'final' and instance.customer_id:
                Customer.objects.filter(pk=instance.customer_id).update(
                    current_balance=F('current_balance') + new_total_amount
                )
        else:
            if old_status == 'final' and new_status == 'final' and instance.customer_id:
                balance_delta = new_total_amount - old_total_amount
                if balance_delta != 0:
                    Customer.objects.filter(pk=instance.customer_id).update(
                        current_balance=F('current_balance') + balance_delta
                    )
            elif old_status != 'final' and new_status == 'final' and instance.customer_id:
                Customer.objects.filter(pk=instance.customer_id).update(
                    current_balance=F('current_balance') + new_total_amount
                )
            elif old_status == 'final' and new_status != 'final' and old_customer_id:
                Customer.objects.filter(pk=old_customer_id).update(
                    current_balance=F('current_balance') - old_total_amount
                )

        if (
            items_data is not None
            or old_customer_id != instance.customer_id
            or old_status != new_status
            or old_place_of_supply != instance.place_of_supply
            or old_total_amount != new_total_amount
        ):
            transaction.on_commit(lambda invoice_id=instance.id: _rebuild_sales_invoice_ledger(invoice_id))

        if items_data is not None:
            try:
                from billing.hsn_learn import learn_hsn_gst_from_item_dicts
                learn_hsn_gst_from_item_dicts(instance.created_by, items_data)
            except Exception:
                pass

        return instance

from .serializers_sidecar import PartyMetaSerializer
from .models_sidecar import PartyMeta

class VendorSerializer(serializers.ModelSerializer):
    created_by = serializers.PrimaryKeyRelatedField(read_only=True)
    # Rudra (#212): saved GSTIN that fails the checksum/state check -> 'Invalid GSTIN, please correct'
    gstin_warning = serializers.SerializerMethodField()

    def get_gstin_warning(self, obj):
        from billing.gst_utils import gstin_warning
        return gstin_warning(getattr(obj, 'gstin', None))

    # Accepted for FE compatibility but ignored — PartyMeta is customer-only
    meta = serializers.JSONField(required=False, write_only=True)
    linked_customer = serializers.SerializerMethodField()

    def get_linked_customer(self, obj):
        from billing.party_link import counterpart_payload
        return counterpart_payload(vendor=obj).get('linked_customer')
    
    class Meta:
        model = Vendor
        fields = [
            'id', 'name', 'email', 'phone', 'gstin', 'pan', 'address', 'state',
            'created_by', 'created_at', 'meta', 'linked_customer', 'gstin_warning',
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'linked_customer', 'gstin_warning']

    def validate_email(self, value):
        if value:
            # Check for duplicate email within the same user's vendors
            user = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
            queryset = Vendor.objects.filter(email=value, created_by=user)
            if self.instance:
                queryset = queryset.exclude(pk=self.instance.pk)
            if queryset.exists():
                raise serializers.ValidationError("A vendor with this email already exists.")
        return value

    def validate_pan(self, value):
        pan = (value or '').strip().upper()
        if not pan:
            return None
        import re
        if not re.fullmatch(r'^[A-Z]{5}[0-9]{4}[A-Z]$', pan):
            raise serializers.ValidationError('Invalid PAN format (e.g. ABCDE1234F).')
        return pan

    def validate_gstin(self, value):
        from billing.gst_utils import validate_gstin_format, GSTIN_INVALID_MSG
        _pan = (self.initial_data or {}).get('pan') if hasattr(self, 'initial_data') else None
        try:
            gstin = validate_gstin_format(value, pan=_pan, legacy=getattr(self.instance, 'gstin', None))
        except ValueError as exc:
            raise serializers.ValidationError(str(exc) or GSTIN_INVALID_MSG)
        if not gstin:
            return None
        user = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
        qs = Vendor.objects.filter(created_by=user, gstin__iexact=gstin)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                f"A vendor with GSTIN {gstin} already exists for this business."
            )
        return gstin

    def create(self, validated_data):
        # PartyMeta is customer-only — never pass vendor= (was causing silent 500)
        validated_data.pop('meta', None)
        validated_data['created_by'] = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
        # Sync state from GSTIN prefix when state blank
        gstin = (validated_data.get('gstin') or '').strip()
        if gstin and len(gstin) >= 2 and not (validated_data.get('state') or '').strip():
            from billing.gst_utils import get_state_code_from_gstin, CODE_TO_STATE_NAME
            code = get_state_code_from_gstin(gstin)
            if code and code in CODE_TO_STATE_NAME:
                validated_data['state'] = CODE_TO_STATE_NAME[code]
        # Auto-fill PAN from GSTIN when PAN blank
        if gstin and len(gstin) >= 12 and not (validated_data.get('pan') or '').strip():
            validated_data['pan'] = gstin[2:12]

        try:
            vendor = Vendor.objects.create(**validated_data)
        except Exception as exc:
            raise serializers.ValidationError({'detail': f'Could not create vendor: {exc}'}) from exc
        from billing.party_link import autolink_vendor
        autolink_vendor(vendor, validated_data['created_by'])
        return vendor

    def update(self, instance, validated_data):
        validated_data.pop('meta', None)
        gstin = (validated_data.get('gstin') if 'gstin' in validated_data else instance.gstin) or ''
        gstin = str(gstin).strip().upper()
        pan = validated_data.get('pan') if 'pan' in validated_data else instance.pan
        if gstin and len(gstin) >= 12 and not (pan or '').strip():
            validated_data['pan'] = gstin[2:12]

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        try:
            instance.save()
        except Exception as exc:
            raise serializers.ValidationError({'detail': f'Could not update vendor: {exc}'}) from exc
        from billing.party_link import autolink_vendor
        tenant = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
        autolink_vendor(instance, tenant)
        return instance
    

class CustomerSerializer(serializers.ModelSerializer):
    created_by = serializers.PrimaryKeyRelatedField(read_only=True)
    # Rudra (#212): saved GSTIN that fails the checksum/state check -> 'Invalid GSTIN, please correct'
    gstin_warning = serializers.SerializerMethodField()

    def get_gstin_warning(self, obj):
        from billing.gst_utils import gstin_warning
        return gstin_warning(getattr(obj, 'gstin', None))

    meta = PartyMetaSerializer(required=False)
    linked_vendor = serializers.SerializerMethodField()

    def get_linked_vendor(self, obj):
        from billing.party_link import counterpart_payload
        return counterpart_payload(customer=obj).get('linked_vendor')
    
    class Meta:
        model = Customer
        fields = [
            'id', 'name', 'email', 'phone', 'gstin', 'address', 'state',
            'credit_limit', 'current_balance', 'allow_credit',
            'created_by', 'created_at', 'meta', 'linked_vendor', 'gstin_warning',
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'current_balance', 'linked_vendor', 'gstin_warning']

    def validate_email(self, value):
        if value:
            # Check for duplicate email within the same user's customers
            user = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
            queryset = Customer.objects.filter(email=value, created_by=user)
            if self.instance:
                queryset = queryset.exclude(pk=self.instance.pk)
            if queryset.exists():
                raise serializers.ValidationError("A customer with this email already exists.")
        return value

    def validate_gstin(self, value):
        from billing.gst_utils import validate_gstin_format, GSTIN_INVALID_MSG
        try:
            norm_value = validate_gstin_format(value, legacy=getattr(self.instance, 'gstin', None)) or None
        except ValueError as exc:
            raise serializers.ValidationError(str(exc) or GSTIN_INVALID_MSG)

        if norm_value:
            norm_value = norm_value.strip().upper()
            request = self.context.get('request')
            user = None
            if request and hasattr(request, 'user') and request.user.is_authenticated:
                user = getattr(request.user, 'active_tenant', request.user)
            elif self.instance and getattr(self.instance, 'created_by', None):
                user = self.instance.created_by

            if user:
                qs = Customer.objects.filter(created_by=user, gstin__iexact=norm_value)
                if self.instance and self.instance.pk:
                    qs = qs.exclude(pk=self.instance.pk)
                existing = qs.first()
                if existing:
                    raise serializers.ValidationError(
                        f"A customer with GSTIN '{norm_value}' already exists: '{existing.name}'."
                    )
        return norm_value

    def create(self, validated_data):
        meta_data = validated_data.pop('meta', None)
        validated_data['created_by'] = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
        
        customer = super().create(validated_data)
        
        if meta_data:
            PartyMeta.objects.create(customer=customer, **meta_data)
        else:
            PartyMeta.objects.create(customer=customer)
        from billing.party_link import autolink_customer
        autolink_customer(customer, validated_data['created_by'])
        return customer

    def update(self, instance, validated_data):
        meta_data = validated_data.pop('meta', None)
        
        # Update customer fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        
        # Update meta fields
        if meta_data:
            meta, created = PartyMeta.objects.get_or_create(customer=instance)
            for attr, value in meta_data.items():
                setattr(meta, attr, value)
            meta.save()
        from billing.party_link import autolink_customer
        tenant = getattr(self.context['request'].user, 'active_tenant', self.context['request'].user)
        autolink_customer(instance, tenant)
        return instance

    def to_representation(self, instance):
        try:
            _ = instance.meta
        except Exception:
            try:
                PartyMeta.objects.get_or_create(customer=instance)
            except Exception:
                pass
        ret = super().to_representation(instance)
        meta = getattr(instance, 'meta', None)
        ret['preview_templates'] = getattr(meta, 'preview_templates', {}) or {}
        ret['shipping_addresses'] = getattr(meta, 'shipping_addresses', []) or []
        return ret

class PaymentSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    created_by = serializers.PrimaryKeyRelatedField(read_only=True)
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    invoice_number = serializers.CharField(source='invoice.invoice_number', read_only=True, default='')
    unapplied_amount = serializers.SerializerMethodField()
    adjustments = serializers.SerializerMethodField()

    class Meta:
        model = Payment
        fields = [
            'id', 'customer', 'customer_name', 'invoice', 'invoice_number', 'date', 'amount',
            'mode', 'reference', 'notes', 'supply_kind', 'adjusted_on', 'created_by', 'created_at',
            'unapplied_amount', 'adjustments', 'gst_rate', 'place_of_supply', 'receipt_voucher_number',
            'bank_account_id',
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'invoice_number', 'receipt_voucher_number']
        extra_kwargs = {'gst_rate': {'required': False, 'allow_null': True},
                        'place_of_supply': {'required': False, 'allow_blank': True},
                        'bank_account_id': {'required': False, 'allow_blank': True}}

    def to_internal_value(self, data):
        # 'unknown' rate -> 18% (Rule 50 proviso); 'unknown' POS kept as UNKNOWN -> inter-state (IGST).
        if hasattr(data, 'copy'):
            data = data.copy()
        else:
            data = dict(data)
        self._rate_given = 'gst_rate' in data
        self._pos_given = 'place_of_supply' in data
        if str(data.get('gst_rate', '')).strip().lower() == 'unknown':
            data['gst_rate'] = '18'
        elif data.get('gst_rate') == '':
            data['gst_rate'] = None
        return super().to_internal_value(data)

    def get_unapplied_amount(self, obj):
        from billing.advances import unapplied_amount
        return str(unapplied_amount(obj))

    def get_adjustments(self, obj):
        return [
            {'id': str(a.id), 'invoice': str(a.invoice_id), 'invoice_number': a.invoice.invoice_number,
             'date': str(a.date), 'amount': str(a.gross), 'reversed_on': str(a.reversed_on) if a.reversed_on else None}
            for a in obj.adjustments.all()
        ]

    def validate(self, attrs):
        customer = attrs.get('customer') or getattr(self.instance, 'customer', None)
        invoice = attrs.get('invoice', getattr(self.instance, 'invoice', None))
        amount = Decimal(str(attrs.get('amount', getattr(self.instance, 'amount', 0) or 0)))

        if amount <= 0:
            raise serializers.ValidationError({'amount': 'Amount must be greater than 0.'})

        if invoice:
            if getattr(invoice, 'status', None) == 'draft':
                raise serializers.ValidationError({'invoice': 'Payments cannot be linked to draft invoices.'})

            if customer and invoice.customer_id != customer.id:
                raise serializers.ValidationError({'invoice': 'Selected invoice does not belong to the selected customer.'})

            outstanding = Decimal(str(invoice.total_amount or 0)) - Decimal(str(invoice.amount_paid or 0))
            # On update, current payment is already included in invoice.amount_paid if linked to same invoice.
            if self.instance and self.instance.invoice_id == invoice.id:
                outstanding += Decimal(str(self.instance.amount or 0))

            if amount > outstanding:
                raise serializers.ValidationError({
                    'amount': f'Amount exceeds invoice outstanding (max {outstanding:.2f}).'
                })
        elif not customer:
            raise serializers.ValidationError({'customer': 'Customer is required.'})

        pay_date = attrs.get('date', getattr(self.instance, 'date', None))
        if invoice and pay_date and invoice.invoice_date and pay_date < invoice.invoice_date:
            # R18 P0-A: money received before the invoice date is an advance (GST at receipt for services).
            raise serializers.ValidationError({'date': (
                f'Receipt date {pay_date:%d/%m/%Y} is before invoice {invoice.invoice_number} '
                f'({invoice.invoice_date:%d/%m/%Y}). Record it as an advance and apply it to the invoice later.')})

        # R18 P1: GSTR-1 filed-month lock for advances (unlinked receipts feed GSTR-1 'at'), same rule as
        # advance applications (billing.advances._check_open_period).
        self._check_filed(attrs, invoice, pay_date)
        if not invoice:
            self._check_classified(attrs)
        else:
            attrs['supply_kind'] = ''
            attrs['gst_rate'] = None
            attrs['place_of_supply'] = ''
        return attrs

    def _check_classified(self, attrs):
        """R18 (Rudra CA): money kept as an advance must be classified by the user; never a silent default."""
        kind = (attrs.get('supply_kind', getattr(self.instance, 'supply_kind', '')) or '').strip().lower()
        if kind not in ('goods', 'services'):
            raise serializers.ValidationError({'supply_kind': (
                'Classify the advance (or the part not applied to invoices) as goods or services before saving.')})
        if kind == 'goods':
            attrs['gst_rate'] = None
            attrs['place_of_supply'] = ''
            return
        rate = attrs.get('gst_rate', getattr(self.instance, 'gst_rate', None))
        pos = (attrs.get('place_of_supply', getattr(self.instance, 'place_of_supply', '')) or '').strip()
        if rate is None:
            raise serializers.ValidationError({'gst_rate': (
                'A service advance needs a GST rate. Choose "Unknown" to use 18% (Rule 50 proviso).')})
        # Rudra CA (R19): POS is mandatory on service advances; no 'unknown' / 97. Default = customer state.
        from billing.gst_utils import CODE_TO_STATE_NAME, normalize_state_code
        code = normalize_state_code(pos) if pos and pos.upper() != 'UNKNOWN' else None
        if not code or code == '97':
            raise serializers.ValidationError({'place_of_supply': (
                'Select the place of supply (state) for this service advance.')})
        attrs['place_of_supply'] = CODE_TO_STATE_NAME[code]
        if rate < 0 or rate > 28:
            raise serializers.ValidationError({'gst_rate': 'GST rate must be between 0 and 28.'})

    def _check_filed(self, attrs, invoice, pay_date):
        from billing.advances import is_gstr1_filed
        request = self.context.get('request')
        if not request:
            return
        tenant = getattr(request.user, 'active_tenant', request.user)
        checks = []
        if not invoice and pay_date:
            checks.append(pay_date)
        inst = self.instance
        if inst is not None and not inst.invoice_id and inst.date:
            changed = any(k in attrs and attrs[k] != getattr(inst, k) for k in
                          ('date', 'amount', 'customer', 'invoice', 'supply_kind'))
            if changed:
                checks.append(inst.date)
        for d in checks:
            if is_gstr1_filed(tenant, d):
                raise serializers.ValidationError({'date': FILED_MONTH_MESSAGE})

    def create(self, validated_data):
        user = self.context['request'].user
        validated_data['created_by'] = getattr(user, 'active_tenant', user)
        # Allocate the RV number before insert so the receipt journals can carry it in their narration.
        if not validated_data.get('invoice') and validated_data.get('supply_kind') == 'services':
            from billing.sequence_service import allocate_next_number
            validated_data['receipt_voucher_number'] = allocate_next_number(
                validated_data['created_by'], document_type='receipt_voucher')
        return _with_receipt_voucher(super().create(validated_data))

    def update(self, instance, validated_data):
        return _with_receipt_voucher(super().update(instance, validated_data))


FILED_MONTH_MESSAGE = "This month's GSTR-1 is filed. Record the correction in the current month"


def _with_receipt_voucher(payment):
    """Rule 50: every service advance (incl. the remainder of a receipt) gets a sequential receipt voucher."""
    if payment.invoice_id or payment.supply_kind != 'services' or payment.receipt_voucher_number:
        return payment
    from billing.sequence_service import allocate_next_number
    number = allocate_next_number(payment.created_by, document_type='receipt_voucher')
    Payment.objects.filter(pk=payment.pk).update(receipt_voucher_number=number)
    payment.receipt_voucher_number = number
    return payment