from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework import serializers

from crm.billing_utils import (
    compute_document_totals,
    compute_line_item_totals,
    next_crm_sequence,
)
from crm.models import (
    AgencyInvoice,
    AgencyInvoiceItem,
    AgencyPayment,
    AgencyQuote,
    AgencyQuoteItem,
)
from lead_ops.permissions import get_active_tenant


class AgencyQuoteItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = AgencyQuoteItem
        fields = [
            'id',
            'order',
            'name',
            'description',
            'sac_code',
            'billing_unit',
            'quantity',
            'unit_price',
            'discount_percent',
            'gst_rate',
            'tax_amount',
            'line_total',
        ]
        read_only_fields = ['id', 'tax_amount', 'line_total']


class AgencyQuoteSerializer(serializers.ModelSerializer):
    items = AgencyQuoteItemSerializer(many=True)
    account_name = serializers.CharField(source='account.name', read_only=True, default='')
    contact_name = serializers.SerializerMethodField()
    deal_title = serializers.CharField(source='deal.title', read_only=True, default='')

    class Meta:
        model = AgencyQuote
        fields = [
            'id',
            'quote_number',
            'deal',
            'deal_title',
            'account',
            'account_name',
            'contact',
            'contact_name',
            'owner',
            'title',
            'public_token',
            'status',
            'issue_date',
            'valid_until',
            'viewed_at',
            'responded_at',
            'client_response_note',
            'currency',
            'subtotal',
            'discount_amount',
            'tax_total',
            'total_amount',
            'place_of_supply',
            'terms_and_conditions',
            'notes',
            'items',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'public_token',
            'viewed_at',
            'responded_at',
            'client_response_note',
            'subtotal',
            'discount_amount',
            'tax_total',
            'total_amount',
            'created_at',
            'updated_at',
        ]
        extra_kwargs = {
            'quote_number': {'required': False, 'allow_blank': True},
        }

    def get_contact_name(self, obj):
        return str(obj.contact) if obj.contact_id else ''

    def validate_items(self, value):
        if not value:
            raise serializers.ValidationError('At least one service line item is required.')
        return value

    def validate_custom_data(self, value):
        request = self.context.get('request')
        if not request:
            return value
        from crm.validators import validate_custom_data
        from lead_ops.permissions import get_active_tenant

        tenant = get_active_tenant(request.user)
        enforce_required = self.instance is None
        return validate_custom_data(tenant.id, 'invoice', value, enforce_required=enforce_required)

    def _save_items_and_totals(self, quote: AgencyQuote, items_data: list[dict]):
        totals = compute_document_totals(items_data)
        quote.subtotal = totals['subtotal']
        quote.discount_amount = totals['discount_amount']
        quote.tax_total = totals['tax_total']
        quote.total_amount = totals['total_amount']
        quote.save()

        quote.items.all().delete()
        bulk_items = []
        for idx, item in enumerate(items_data, start=1):
            calc = compute_line_item_totals(item)
            bulk_items.append(
                AgencyQuoteItem(
                    quote=quote,
                    order=item.get('order', idx),
                    name=item['name'],
                    description=item.get('description', ''),
                    sac_code=item.get('sac_code', '9983'),
                    billing_unit=item.get('billing_unit', 'fixed'),
                    quantity=item.get('quantity', 1),
                    unit_price=item.get('unit_price', 0),
                    discount_percent=item.get('discount_percent', 0),
                    gst_rate=item.get('gst_rate', 18),
                    tax_amount=calc['tax_amount'],
                    line_total=calc['line_total'],
                )
            )
        AgencyQuoteItem.objects.bulk_create(bulk_items)

    def create(self, validated_data):
        items_data = validated_data.pop('items')
        tenant = get_active_tenant(self.context['request'].user)
        if not validated_data.get('quote_number'):
            validated_data['quote_number'] = next_crm_sequence(
                AgencyQuote, tenant, 'quote_number', 'QT-CRM'
            )
        with transaction.atomic():
            quote = AgencyQuote.objects.create(**validated_data)
            self._save_items_and_totals(quote, items_data)
        return quote

    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        with transaction.atomic():
            for attr, val in validated_data.items():
                setattr(instance, attr, val)
            if items_data is not None:
                self._save_items_and_totals(instance, items_data)
            else:
                instance.save()
        return instance


class PublicQuoteResponseSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=['accept', 'reject'])
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True, default='')


class AgencyPaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = AgencyPayment
        fields = [
            'id',
            'amount',
            'payment_date',
            'method',
            'reference_number',
            'notes',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']


class AgencyInvoiceItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = AgencyInvoiceItem
        fields = [
            'id',
            'order',
            'name',
            'description',
            'sac_code',
            'billing_unit',
            'quantity',
            'unit_price',
            'discount_percent',
            'gst_rate',
            'tax_amount',
            'line_total',
        ]
        read_only_fields = ['id', 'tax_amount', 'line_total']


class AgencyInvoiceSerializer(serializers.ModelSerializer):
    items = AgencyInvoiceItemSerializer(many=True)
    payments = AgencyPaymentSerializer(many=True, read_only=True)
    account_name = serializers.CharField(source='account.name', read_only=True, default='')
    contact_name = serializers.SerializerMethodField()
    deal_title = serializers.CharField(source='deal.title', read_only=True, default='')

    class Meta:
        model = AgencyInvoice
        fields = [
            'id',
            'invoice_number',
            'quote',
            'deal',
            'deal_title',
            'account',
            'account_name',
            'contact',
            'contact_name',
            'invoice_type',
            'milestone_label',
            'status',
            'issue_date',
            'due_date',
            'currency',
            'subtotal',
            'tax_total',
            'total_amount',
            'amount_paid',
            'balance_due',
            'place_of_supply',
            'payment_link_url',
            'upi_qr_payload',
            'erp_invoice_id',
            'custom_data',
            'notes',
            'items',
            'payments',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'subtotal',
            'tax_total',
            'total_amount',
            'amount_paid',
            'balance_due',
            'created_at',
            'updated_at',
        ]
        extra_kwargs = {
            'invoice_number': {'required': False, 'allow_blank': True},
        }

    def get_contact_name(self, obj):
        return str(obj.contact) if obj.contact_id else ''

    def validate_items(self, value):
        if not value:
            raise serializers.ValidationError('At least one service line item is required.')
        return value

    def validate_custom_data(self, value):
        request = self.context.get('request')
        if not request:
            return value
        from crm.validators import validate_custom_data
        from lead_ops.permissions import get_active_tenant

        tenant = get_active_tenant(request.user)
        enforce_required = self.instance is None
        return validate_custom_data(tenant.id, 'invoice', value, enforce_required=enforce_required)

    def _save_items_and_totals(self, invoice: AgencyInvoice, items_data: list[dict]):
        totals = compute_document_totals(items_data)
        invoice.subtotal = totals['subtotal']
        invoice.tax_total = totals['tax_total']
        invoice.total_amount = totals['total_amount']
        invoice.balance_due = max(Decimal('0.00'), totals['total_amount'] - (invoice.amount_paid or Decimal('0.00')))
        invoice.save()

        invoice.items.all().delete()
        bulk_items = []
        for idx, item in enumerate(items_data, start=1):
            calc = compute_line_item_totals(item)
            bulk_items.append(
                AgencyInvoiceItem(
                    invoice=invoice,
                    order=item.get('order', idx),
                    name=item['name'],
                    description=item.get('description', ''),
                    sac_code=item.get('sac_code', '9983'),
                    billing_unit=item.get('billing_unit', 'fixed'),
                    quantity=item.get('quantity', 1),
                    unit_price=item.get('unit_price', 0),
                    discount_percent=item.get('discount_percent', 0),
                    gst_rate=item.get('gst_rate', 18),
                    tax_amount=calc['tax_amount'],
                    line_total=calc['line_total'],
                )
            )
        AgencyInvoiceItem.objects.bulk_create(bulk_items)

    def create(self, validated_data):
        items_data = validated_data.pop('items')
        tenant = get_active_tenant(self.context['request'].user)
        if not validated_data.get('invoice_number'):
            validated_data['invoice_number'] = next_crm_sequence(
                AgencyInvoice, tenant, 'invoice_number', 'INV-CRM'
            )
        with transaction.atomic():
            invoice = AgencyInvoice.objects.create(**validated_data)
            self._save_items_and_totals(invoice, items_data)
        return invoice

    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        with transaction.atomic():
            for attr, val in validated_data.items():
                setattr(instance, attr, val)
            if items_data is not None:
                self._save_items_and_totals(instance, items_data)
            else:
                instance.save()
        return instance


class ConvertQuoteToInvoiceSerializer(serializers.Serializer):
    invoice_type = serializers.ChoiceField(
        choices=['standard', 'milestone_advance', 'retainer_recurring', 'final_settlement'],
        default='standard',
    )
    percentage = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=Decimal('1.00'),
        max_value=Decimal('100.00'),
        default=Decimal('100.00'),
    )
    milestone_label = serializers.CharField(max_length=120, required=False, allow_blank=True, default='')
    due_date = serializers.DateField(required=False, default=timezone.localdate)


class RecordAgencyPaymentSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.01'))
    payment_date = serializers.DateField(required=False, default=timezone.localdate)
    method = serializers.ChoiceField(
        choices=['upi', 'bank_transfer', 'card', 'cash', 'cheque', 'cashfree'],
        default='upi',
    )
    reference_number = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    notes = serializers.CharField(required=False, allow_blank=True, default='')
