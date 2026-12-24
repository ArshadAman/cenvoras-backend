from rest_framework import serializers

from crm.models_automations import (
    AutomationFlow,
    AutomationRun,
    EmailCampaign,
    ReferralRecord,
)


class AutomationFlowSerializer(serializers.ModelSerializer):
    class Meta:
        model = AutomationFlow
        fields = [
            'id',
            'name',
            'trigger_event',
            'requires_approval',
            'nodes_json',
            'is_active',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class AutomationRunSerializer(serializers.ModelSerializer):
    flow_name = serializers.CharField(source='flow.name', read_only=True)

    class Meta:
        model = AutomationRun
        fields = [
            'id',
            'flow',
            'flow_name',
            'payload_json',
            'log_json',
            'status',
            'approved_by',
            'approved_at',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'log_json',
            'status',
            'approved_by',
            'approved_at',
            'created_at',
            'updated_at',
        ]


class EmailCampaignSerializer(serializers.ModelSerializer):
    class Meta:
        model = EmailCampaign
        fields = [
            'id',
            'channel_account',
            'name',
            'subject',
            'body',
            'recipient_filter_json',
            'status',
            'scheduled_for',
            'sent_count',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'sent_count', 'created_at', 'updated_at']


class ReferralRecordSerializer(serializers.ModelSerializer):
    deal_title = serializers.CharField(source='deal.title', read_only=True)

    class Meta:
        model = ReferralRecord
        fields = [
            'id',
            'deal',
            'deal_title',
            'referred_by_contact',
            'commission_amount',
            'status',
            'notes',
            'paid_at',
            'created_at',
        ]
        read_only_fields = ['id', 'paid_at', 'created_at']
