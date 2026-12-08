from decimal import Decimal

from rest_framework import serializers

from crm.models import Deal, Pipeline, PipelineStage
from crm.validators import validate_custom_data
from lead_ops.permissions import get_active_tenant


class PipelineStageSerializer(serializers.ModelSerializer):
    class Meta:
        model = PipelineStage
        fields = [
            'id',
            'pipeline',
            'name',
            'order',
            'win_probability',
            'is_won',
            'is_lost',
            'rotten_days',
            'color',
        ]
        read_only_fields = ['id', 'pipeline']


class PipelineSerializer(serializers.ModelSerializer):
    stages = PipelineStageSerializer(many=True, read_only=True)

    class Meta:
        model = Pipeline
        fields = ['id', 'name', 'is_default', 'is_active', 'stages', 'created_at']
        read_only_fields = ['id', 'created_at']


class DealSerializer(serializers.ModelSerializer):
    stage_name = serializers.CharField(source='stage.name', read_only=True)
    stage_color = serializers.CharField(source='stage.color', read_only=True)
    win_probability = serializers.IntegerField(source='stage.win_probability', read_only=True)
    account_name = serializers.CharField(source='account.name', read_only=True, default='')
    contact_name = serializers.SerializerMethodField()
    owner_name = serializers.SerializerMethodField()
    weighted_value = serializers.SerializerMethodField()

    class Meta:
        model = Deal
        fields = [
            'id',
            'pipeline',
            'stage',
            'stage_name',
            'stage_color',
            'win_probability',
            'stage_entered_at',
            'account',
            'account_name',
            'primary_contact',
            'contact_name',
            'lead_origin',
            'title',
            'value',
            'weighted_value',
            'currency',
            'expected_close_date',
            'owner',
            'owner_name',
            'assigned_employee',
            'status',
            'closed_at',
            'lost_reason',
            'source',
            'is_locked',
            'is_rotten',
            'last_activity_at',
            'billing_quotation_id',
            'billing_invoice_id',
            'custom_data',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'stage_entered_at',
            'closed_at',
            'is_rotten',
            'last_activity_at',
            'created_at',
            'updated_at',
        ]

    def get_contact_name(self, obj):
        if not obj.primary_contact_id:
            return ''
        return str(obj.primary_contact)

    def get_owner_name(self, obj):
        if not obj.owner_id:
            return ''
        return obj.owner.get_full_name() or obj.owner.username

    def get_weighted_value(self, obj):
        prob = getattr(obj.stage, 'win_probability', 0) if obj.stage_id else 0
        val = obj.value or Decimal('0.00')
        return round(val * Decimal(prob) / Decimal('100'), 2)

    def validate_custom_data(self, value):
        tenant = get_active_tenant(self.context['request'].user)
        enforce_required = self.instance is None
        return validate_custom_data(tenant.id, 'deal', value, enforce_required=enforce_required)


class MoveDealStageSerializer(serializers.Serializer):
    stage_id = serializers.UUIDField()
    lost_reason = serializers.CharField(max_length=255, required=False, allow_blank=True, default='')


class ConvertLeadSerializer(serializers.Serializer):
    create_account = serializers.BooleanField(default=True)
    account_name = serializers.CharField(max_length=200, required=False, allow_blank=True, default='')
    create_deal = serializers.BooleanField(default=True)
    pipeline_id = serializers.UUIDField(required=False, allow_null=True)
    deal_title = serializers.CharField(max_length=200, required=False, allow_blank=True, default='')
    deal_value = serializers.DecimalField(max_digits=14, decimal_places=2, required=False, default=Decimal('0.00'))
