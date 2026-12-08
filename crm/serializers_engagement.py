from rest_framework import serializers

from crm.models import ActivityLog, Task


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
            'lead',
            'lead_name',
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
