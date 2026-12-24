from decimal import Decimal

from rest_framework import serializers

from crm.models_portal import (
    AssetCollection,
    ClientApproval,
    ClientPortalSettings,
    DealExpense,
    PromoCode,
    ProposalSignature,
    QuotePaymentSchedule,
)


class ClientPortalSettingsSerializer(serializers.ModelSerializer):
    gateway_key_id = serializers.CharField(write_only=True, required=False, allow_blank=True)
    gateway_secret = serializers.CharField(write_only=True, required=False, allow_blank=True)
    webhook_secret = serializers.CharField(write_only=True, required=False, allow_blank=True)
    has_gateway_credentials = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ClientPortalSettings
        fields = [
            'id',
            'slug',
            'is_enabled',
            'brand_name',
            'logo_url',
            'primary_color',
            'welcome_message',
            'visible_sections',
            'enable_whatsapp_otp',
            'enable_tips',
            'payment_provider',
            'upi_vpa',
            'upi_payee_name',
            'gateway_key_id',
            'gateway_secret',
            'webhook_secret',
            'has_gateway_credentials',
            'updated_at',
        ]
        read_only_fields = ['id', 'has_gateway_credentials', 'updated_at']

    def get_has_gateway_credentials(self, obj) -> bool:
        return bool(obj.gateway_key_id_encrypted and obj.gateway_secret_encrypted)

    def update(self, instance, validated_data):
        key_id = validated_data.pop('gateway_key_id', None)
        secret = validated_data.pop('gateway_secret', None)
        webhook_secret = validated_data.pop('webhook_secret', None)
        for attr, val in validated_data.items():
            setattr(instance, attr, val)
        if key_id is not None or secret is not None or webhook_secret is not None:
            instance.set_gateway_credentials(
                key_id=key_id,
                secret=secret,
                webhook_secret=webhook_secret,
            )
        instance.save()
        return instance


class PromoCodeSerializer(serializers.ModelSerializer):
    class Meta:
        model = PromoCode
        fields = [
            'id',
            'code',
            'discount_type',
            'value',
            'max_uses',
            'used_count',
            'valid_until',
            'is_active',
            'created_at',
        ]
        read_only_fields = ['id', 'used_count', 'created_at']

    def validate_code(self, value):
        return value.strip().upper()

    def validate_value(self, value):
        if value <= Decimal('0'):
            raise serializers.ValidationError('Discount value must be greater than zero.')
        return value

    def validate(self, attrs):
        dtype = attrs.get('discount_type', getattr(self.instance, 'discount_type', 'percent'))
        val = attrs.get('value', getattr(self.instance, 'value', Decimal('0')))
        if dtype == 'percent' and val > Decimal('100'):
            raise serializers.ValidationError({'value': 'Percentage discount cannot exceed 100.'})
        return attrs


class ProposalSignatureSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProposalSignature
        fields = [
            'id',
            'quote',
            'signer_name',
            'signer_email',
            'signature_type',
            'signature_data',
            'selected_options_json',
            'consent_text',
            'ip_address',
            'user_agent',
            'document_sha256',
            'signed_at',
        ]
        read_only_fields = fields


class QuotePaymentScheduleSerializer(serializers.ModelSerializer):
    class Meta:
        model = QuotePaymentSchedule
        fields = [
            'id',
            'order',
            'label',
            'percent',
            'amount',
            'due_rule',
            'due_days',
            'fixed_due_date',
            'generated_invoice',
        ]
        read_only_fields = ['id', 'generated_invoice']


class AssetCollectionSerializer(serializers.ModelSerializer):
    class Meta:
        model = AssetCollection
        fields = ['id', 'name', 'description', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']


class ClientApprovalSerializer(serializers.ModelSerializer):
    class Meta:
        model = ClientApproval
        fields = [
            'id',
            'collection',
            'deal',
            'contact',
            'title',
            'description',
            'file_url',
            'external_url',
            'status',
            'client_comment',
            'decided_at',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'decided_at', 'created_at', 'updated_at']


class DealExpenseSerializer(serializers.ModelSerializer):
    class Meta:
        model = DealExpense
        fields = [
            'id',
            'deal',
            'category',
            'description',
            'amount',
            'incurred_date',
            'receipt_url',
            'approval_status',
            'approved_by',
            'approved_at',
            'created_by',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'approval_status',
            'approved_by',
            'approved_at',
            'created_by',
            'created_at',
            'updated_at',
        ]

    def validate_amount(self, value):
        if value <= Decimal('0'):
            raise serializers.ValidationError('Expense amount must be greater than zero.')
        return value
