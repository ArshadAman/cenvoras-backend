from rest_framework import serializers

from crm.models import (
    MetaAdConnection,
    MetaAdMediaAsset,
    MetaAutomationRule,
    MetaConversionEvent,
    MetaCustomAudience,
    MetaLeadFormMapping,
    MetaLeadWebhookEvent,
    MetaManagedCampaign,
)


class MetaAdConnectionSerializer(serializers.ModelSerializer):
    """Sanitized representation of MetaAdConnection — never exposes access tokens."""

    target_campaign_name = serializers.CharField(
        source='target_campaign.name',
        read_only=True,
        default='',
    )
    target_pipeline_name = serializers.CharField(
        source='target_pipeline.name',
        read_only=True,
        default='',
    )
    assign_to_group_name = serializers.CharField(
        source='assign_to_group.name',
        read_only=True,
        default='',
    )

    class Meta:
        model = MetaAdConnection
        fields = [
            'id',
            'meta_user_id',
            'meta_user_name',
            'meta_user_email',
            'page_id',
            'page_name',
            'ad_account_id',
            'ad_account_name',
            'token_expires_at',
            'webhook_subscribed',
            'target_type',
            'target_campaign',
            'target_campaign_name',
            'target_pipeline',
            'target_pipeline_name',
            'assign_to_group',
            'assign_to_group_name',
            'assignment_mode',
            'assign_to_employee',
            'dataset_pixel_id',
            'max_daily_budget',
            'status',
            'last_error',
            'last_lead_at',
            'last_insights_sync_at',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'meta_user_id',
            'meta_user_name',
            'meta_user_email',
            'page_id',
            'page_name',
            'token_expires_at',
            'webhook_subscribed',
            'status',
            'last_error',
            'last_lead_at',
            'last_insights_sync_at',
            'created_at',
            'updated_at',
        ]


class MetaConnectAssetSerializer(serializers.Serializer):
    session_key = serializers.CharField(max_length=128)
    page_id = serializers.CharField(max_length=64)
    ad_account_id = serializers.CharField(max_length=64, required=False, allow_blank=True, default='')
    target_type = serializers.ChoiceField(
        choices=MetaAdConnection.TARGET_CHOICES,
        default='lead_campaign',
    )
    target_campaign = serializers.UUIDField(required=False, allow_null=True)
    target_pipeline = serializers.UUIDField(required=False, allow_null=True)
    assign_to_group = serializers.UUIDField(required=False, allow_null=True)
    dataset_pixel_id = serializers.CharField(max_length=64, required=False, allow_blank=True, default='')


class MetaLeadWebhookEventSerializer(serializers.ModelSerializer):
    page_name = serializers.CharField(source='connection.page_name', read_only=True, default='')

    class Meta:
        model = MetaLeadWebhookEvent
        fields = [
            'id',
            'page_id',
            'page_name',
            'leadgen_id',
            'form_id',
            'ad_id',
            'campaign_id',
            'status',
            'attempts',
            'error_message',
            'created_lead',
            'created_contact',
            'created_deal',
            'processed_at',
            'created_at',
        ]


class MetaLeadFormMappingSerializer(serializers.ModelSerializer):
    target_campaign_name = serializers.CharField(source='target_campaign.name', read_only=True, default='')
    target_pipeline_name = serializers.CharField(source='target_pipeline.name', read_only=True, default='')
    assign_to_group_name = serializers.CharField(source='assign_to_group.name', read_only=True, default='')

    class Meta:
        model = MetaLeadFormMapping
        fields = [
            'id',
            'connection',
            'meta_form_id',
            'meta_form_name',
            'meta_form_status',
            'target_type',
            'target_campaign',
            'target_campaign_name',
            'target_pipeline',
            'target_pipeline_name',
            'assign_to_group',
            'assign_to_group_name',
            'is_active',
            'leads_captured',
            'updated_at',
        ]
        read_only_fields = ['id', 'connection', 'leads_captured', 'updated_at']


class MetaConversionEventSerializer(serializers.ModelSerializer):
    deal_title = serializers.CharField(source='deal.title', read_only=True, default='')

    class Meta:
        model = MetaConversionEvent
        fields = [
            'id',
            'connection',
            'deal',
            'deal_title',
            'stage_name',
            'meta_event_name',
            'event_id',
            'value',
            'currency',
            'status',
            'attempts',
            'response_trace_id',
            'error_message',
            'sent_at',
            'created_at',
        ]


class MetaCustomAudienceSerializer(serializers.ModelSerializer):
    page_name = serializers.CharField(source='connection.page_name', read_only=True, default='')

    class Meta:
        model = MetaCustomAudience
        fields = [
            'id',
            'connection',
            'page_name',
            'stage_key',
            'audience_name',
            'meta_audience_id',
            'member_count_est',
            'last_synced_at',
            'created_at',
        ]


class MetaManagedCampaignSerializer(serializers.ModelSerializer):
    page_name = serializers.CharField(source='connection.page_name', read_only=True, default='')
    ad_account_id = serializers.CharField(source='connection.ad_account_id', read_only=True, default='')

    class Meta:
        model = MetaManagedCampaign
        fields = [
            'id',
            'connection',
            'page_name',
            'ad_account_id',
            'name',
            'goal',
            'budget_mode',
            'special_ad_categories',
            'adsets_tree',
            'status',
            'daily_budget',
            'currency',
            'start_date',
            'end_date',
            'meta_campaign_id',
            'meta_adset_id',
            'meta_creative_id',
            'meta_ad_id',
            'meta_form_id',
            'targeting_summary',
            'creative_preview',
            'error_message',
            'created_at',
            'updated_at',
        ]


class MetaAdMediaAssetSerializer(serializers.ModelSerializer):
    class Meta:
        model = MetaAdMediaAsset
        fields = [
            'id',
            'connection',
            'media_type',
            'filename',
            'mime_type',
            'file_size',
            'meta_image_hash',
            'meta_video_id',
            'thumbnail_url',
            'created_at',
        ]
        read_only_fields = ['id', 'connection', 'created_at']


class MetaAutomationRuleSerializer(serializers.ModelSerializer):
    page_name = serializers.CharField(source='connection.page_name', read_only=True, default='')

    class Meta:
        model = MetaAutomationRule
        fields = [
            'id',
            'connection',
            'page_name',
            'name',
            'metric',
            'operator',
            'threshold',
            'min_spend_guard',
            'action_type',
            'is_active',
            'last_triggered_at',
            'trigger_count',
            'created_at',
        ]
        read_only_fields = ['id', 'last_triggered_at', 'trigger_count', 'created_at']
