from django.utils.text import slugify
from rest_framework import serializers

from crm.models import WebForm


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
