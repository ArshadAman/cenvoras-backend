from rest_framework import serializers

from crm.models import Account, Contact, CustomFieldDefinition, normalize_phone
from crm.validators import validate_custom_data
from lead_ops.permissions import get_active_tenant


MAX_CUSTOM_FIELDS_PER_ENTITY = 20
LOCKED_CORE_FIELD_KEYS = frozenset({
    'id',
    'name',
    'first_name',
    'last_name',
    'phone',
    'email',
    'gstin',
    'deal_value',
    'value',
    'invoice_total',
    'total_amount',
    'status',
})


class CustomFieldDefinitionSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomFieldDefinition
        fields = [
            'id',
            'entity_type',
            'key',
            'label',
            'field_type',
            'options',
            'is_required',
            'show_in_list',
            'order',
            'is_active',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']

    def validate_key(self, value):
        normalized = (value or '').strip().lower()
        if normalized in LOCKED_CORE_FIELD_KEYS:
            raise serializers.ValidationError(
                f'"{normalized}" is a reserved core system field and cannot be used as a custom field key.'
            )
        return normalized

    def validate(self, attrs):
        request = self.context.get('request')
        if request and request.user and self.instance is None:
            tenant = get_active_tenant(request.user)
            entity_type = attrs.get('entity_type')
            if tenant and entity_type:
                count = CustomFieldDefinition.objects.filter(
                    tenant=tenant,
                    entity_type=entity_type,
                ).count()
                if count >= MAX_CUSTOM_FIELDS_PER_ENTITY:
                    raise serializers.ValidationError({
                        'entity_type': f'Maximum {MAX_CUSTOM_FIELDS_PER_ENTITY} custom fields allowed per module.'
                    })
        return attrs


class AccountSerializer(serializers.ModelSerializer):
    owner_name = serializers.SerializerMethodField()
    open_deals_count = serializers.IntegerField(read_only=True, default=0)
    open_deals_value = serializers.DecimalField(
        max_digits=14,
        decimal_places=2,
        read_only=True,
        default=0,
    )
    contacts_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Account
        fields = [
            'id',
            'name',
            'industry',
            'website',
            'phone',
            'email',
            'gstin',
            'address',
            'city',
            'state',
            'country',
            'owner',
            'owner_name',
            'billing_customer_id',
            'custom_data',
            'open_deals_count',
            'open_deals_value',
            'contacts_count',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_owner_name(self, obj):
        if not obj.owner_id:
            return ''
        return obj.owner.get_full_name() or obj.owner.username

    def validate_custom_data(self, value):
        tenant = get_active_tenant(self.context['request'].user)
        enforce_required = self.instance is None
        return validate_custom_data(tenant.id, 'account', value, enforce_required=enforce_required)


class ContactSerializer(serializers.ModelSerializer):
    account_name = serializers.CharField(source='account.name', read_only=True, default='')
    owner_name = serializers.SerializerMethodField()
    open_deals_count = serializers.IntegerField(read_only=True, default=0)
    open_deals_value = serializers.DecimalField(
        max_digits=14,
        decimal_places=2,
        read_only=True,
        default=0,
    )
    allow_duplicate = serializers.BooleanField(write_only=True, required=False, default=False)

    class Meta:
        model = Contact
        fields = [
            'id',
            'account',
            'account_name',
            'lead_origin',
            'first_name',
            'last_name',
            'email',
            'phone',
            'normalized_phone',
            'whatsapp_number',
            'designation',
            'source',
            'tags',
            'owner',
            'owner_name',
            'do_not_call',
            'do_not_email',
            'custom_data',
            'last_contacted_at',
            'open_deals_count',
            'open_deals_value',
            'allow_duplicate',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'normalized_phone', 'lead_origin', 'created_at', 'updated_at']

    def get_owner_name(self, obj):
        if not obj.owner_id:
            return ''
        return obj.owner.get_full_name() or obj.owner.username

    def validate_custom_data(self, value):
        tenant = get_active_tenant(self.context['request'].user)
        enforce_required = self.instance is None
        return validate_custom_data(tenant.id, 'contact', value, enforce_required=enforce_required)

    def validate(self, attrs):
        allow_duplicate = attrs.pop('allow_duplicate', False)
        if self.instance is None and not allow_duplicate:
            tenant = get_active_tenant(self.context['request'].user)
            phone = normalize_phone(attrs.get('phone', ''))
            email = (attrs.get('email') or '').strip().lower()
            if phone:
                existing = Contact.objects.filter(
                    tenant=tenant, is_deleted=False, normalized_phone=phone
                ).only('id', 'first_name', 'last_name').first()
                if existing:
                    raise serializers.ValidationError({
                        'phone': f'Duplicate phone matches existing contact ({existing.id}).',
                    })
            if email:
                existing = Contact.objects.filter(
                    tenant=tenant, is_deleted=False, email__iexact=email
                ).only('id', 'first_name', 'last_name').first()
                if existing:
                    raise serializers.ValidationError({
                        'email': f'Duplicate email matches existing contact ({existing.id}).',
                    })
        return attrs


class MergeRecordsSerializer(serializers.Serializer):
    source_id = serializers.UUIDField()
    target_id = serializers.UUIDField()

    def validate(self, attrs):
        if attrs['source_id'] == attrs['target_id']:
            raise serializers.ValidationError('source_id and target_id must be different.')
        return attrs
