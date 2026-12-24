from rest_framework import serializers

from crm.models_scheduling import (
    Booking,
    BookingRule,
    CRMRolePrivacy,
    Resource,
    ResourceReservation,
)


class BookingRuleSerializer(serializers.ModelSerializer):
    class Meta:
        model = BookingRule
        fields = [
            'id',
            'name',
            'slug',
            'duration_minutes',
            'buffer_minutes',
            'timezone_name',
            'availability_json',
            'host',
            'is_active',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']


class BookingSerializer(serializers.ModelSerializer):
    class Meta:
        model = Booking
        fields = [
            'id',
            'rule',
            'contact',
            'deal',
            'guest_name',
            'guest_email',
            'guest_phone',
            'notes',
            'start_at',
            'end_at',
            'status',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']


class ResourceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Resource
        fields = [
            'id',
            'name',
            'resource_type',
            'internal_cost_rate',
            'is_active',
            'notes',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']


class ResourceReservationSerializer(serializers.ModelSerializer):
    resource_name = serializers.CharField(source='resource.name', read_only=True)

    class Meta:
        model = ResourceReservation
        fields = [
            'id',
            'resource',
            'resource_name',
            'deal',
            'assigned_user',
            'title',
            'start_at',
            'end_at',
            'status',
            'notes',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']

    def validate(self, attrs):
        start = attrs.get('start_at', getattr(self.instance, 'start_at', None))
        end = attrs.get('end_at', getattr(self.instance, 'end_at', None))
        if start and end and end <= start:
            raise serializers.ValidationError({'end_at': 'end_at must be after start_at.'})
        return attrs


class CRMRolePrivacySerializer(serializers.ModelSerializer):
    class Meta:
        model = CRMRolePrivacy
        fields = [
            'id',
            'role_name',
            'hide_finance',
            'hide_cost',
            'hide_contact_pii',
            'can_view_all_leads',
            'can_export_data',
            'can_delete_records',
            'can_approve_discounts',
            'updated_at',
        ]
        read_only_fields = ['id', 'updated_at']
