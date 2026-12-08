from django.db import transaction
from rest_framework import serializers

from crm.billing_utils import (
    compute_document_totals,
    compute_line_item_totals,
    next_crm_sequence,
)
from crm.models import AgencyQuote, AgencyQuoteItem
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
