from django.utils.text import slugify
from rest_framework import serializers

from crm.models import ImportJob, WebForm


class WebFormSerializer(serializers.ModelSerializer):
    public_url = serializers.SerializerMethodField()
    webhook_url = serializers.SerializerMethodField()

    class Meta:
        model = WebForm
        fields = [
            'id',
            'name',
            'slug',
            'webhook_token',
            'fields_config',
            'target_type',
            'target_campaign',
            'target_pipeline',
            'assign_to_group',
            'redirect_url',
            'thank_you_message',
            'show_branding',
            'theme_config',
            'is_active',
            'submissions_count',
            'public_url',
            'webhook_url',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'webhook_token', 'submissions_count', 'created_at', 'updated_at']
        extra_kwargs = {
            'slug': {'required': False, 'allow_blank': True},
        }

    def get_public_url(self, obj):
        return f"https://crm.cenvora.co.in/f/{obj.slug}"

    def get_webhook_url(self, obj):
        return f"/api/crm/webhooks/leads/{obj.webhook_token}/"

    def validate_slug(self, value):
        return slugify(value) if value else ''


class PublicWebFormSubmitSerializer(serializers.Serializer):
    data = serializers.DictField(required=False, default=dict)
    utm = serializers.DictField(required=False, default=dict)
    _hp = serializers.CharField(required=False, allow_blank=True, default='')


class ImportJobSerializer(serializers.ModelSerializer):
    class Meta:
        model = ImportJob
        fields = [
            'id',
            'target_entity',
            'campaign',
            'file_url',
            'column_mapping',
            'status',
            'total_rows',
            'imported_count',
            'skipped_count',
            'error_count',
            'error_report_url',
            'created_at',
            'completed_at',
        ]
        read_only_fields = [
            'id',
            'status',
            'total_rows',
            'imported_count',
            'skipped_count',
            'error_count',
            'error_report_url',
            'created_at',
            'completed_at',
        ]
