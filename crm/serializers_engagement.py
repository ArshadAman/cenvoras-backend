from rest_framework import serializers

from crm.models import ActivityLog, CallScript, MessageTemplate, Task
from crm.template_utils import extract_template_variables


class ActivityLogSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = ActivityLog
        fields = [
            'id',
            'actor',
            'actor_name',
            'activity_type',
            'subject',
            'body',
            'metadata',
            'is_pinned',
            'lead',
            'contact',
            'account',
            'deal',
            'created_at',
        ]
        read_only_fields = ['id', 'actor', 'created_at']

    def get_actor_name(self, obj):
        if not obj.actor_id:
            return 'System'
        return obj.actor.get_full_name() or obj.actor.username


class TaskSerializer(serializers.ModelSerializer):
    assigned_to_name = serializers.SerializerMethodField()
    deal_title = serializers.CharField(source='deal.title', read_only=True, default='')
    account_name = serializers.CharField(source='account.name', read_only=True, default='')
    contact_name = serializers.SerializerMethodField()
    lead_name = serializers.CharField(source='lead.name', read_only=True, default='')
    lead_phone = serializers.CharField(source='lead.phone', read_only=True, default='')
    campaign_id = serializers.UUIDField(source='lead.campaign_id', read_only=True, default=None)
    campaign_name = serializers.CharField(source='lead.campaign.name', read_only=True, default='')
    assigned_employee_name = serializers.CharField(source='assigned_employee.full_name', read_only=True, default='')

    class Meta:
        model = Task
        fields = [
            'id',
            'title',
            'description',
            'task_type',
            'due_at',
            'priority',
            'status',
            'assigned_to',
            'assigned_to_name',
            'assigned_employee',
            'assigned_employee_name',
            'lead',
            'lead_name',
            'lead_phone',
            'campaign_id',
            'campaign_name',
            'source_call_log',
            'contact',
            'contact_name',
            'account',
            'account_name',
            'deal',
            'deal_title',
            'reminder_15m_sent',
            'completed_at',
            'created_at',
        ]
        read_only_fields = ['id', 'reminder_15m_sent', 'completed_at', 'created_at']

    def get_assigned_to_name(self, obj):
        if not obj.assigned_to_id:
            return ''
        return obj.assigned_to.get_full_name() or obj.assigned_to.username

    def get_contact_name(self, obj):
        return str(obj.contact) if obj.contact_id else ''


class CallScriptSerializer(serializers.ModelSerializer):
    campaign_name = serializers.CharField(source='campaign.name', read_only=True, default='')

    class Meta:
        model = CallScript
        fields = [
            'id',
            'name',
            'campaign',
            'campaign_name',
            'body',
            'objections',
            'is_active',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class MessageTemplateSerializer(serializers.ModelSerializer):
    class Meta:
        model = MessageTemplate
        fields = [
            'id',
            'channel',
            'name',
            'subject',
            'body',
            'variables_used',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'variables_used', 'created_at', 'updated_at']

    def create(self, validated_data):
        validated_data['variables_used'] = extract_template_variables(
            validated_data.get('subject', ''),
            validated_data.get('body', ''),
        )
        return super().create(validated_data)

    def update(self, instance, validated_data):
        subject = validated_data.get('subject', instance.subject)
        body = validated_data.get('body', instance.body)
        validated_data['variables_used'] = extract_template_variables(subject, body)
        return super().update(instance, validated_data)


class TemplateRenderPreviewSerializer(serializers.Serializer):
    contact_id = serializers.UUIDField(required=False, allow_null=True)
    deal_id = serializers.UUIDField(required=False, allow_null=True)
    lead_id = serializers.UUIDField(required=False, allow_null=True)


class LogOutreachSerializer(serializers.Serializer):
    channel = serializers.ChoiceField(choices=['email', 'whatsapp'])
    template_id = serializers.UUIDField(required=False, allow_null=True)
    subject = serializers.CharField(max_length=255, required=False, allow_blank=True, default='')
    body = serializers.CharField()
    contact_id = serializers.UUIDField(required=False, allow_null=True)
    deal_id = serializers.UUIDField(required=False, allow_null=True)
    lead_id = serializers.UUIDField(required=False, allow_null=True)
    account_id = serializers.UUIDField(required=False, allow_null=True)
    send_via_api = serializers.BooleanField(default=False)
