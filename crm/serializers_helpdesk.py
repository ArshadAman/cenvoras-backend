from rest_framework import serializers

from crm.models_helpdesk import (
    ChannelAccount,
    Conversation,
    KBArticle,
    Message,
    SLAPolicy,
    Ticket,
    TicketComment,
)


class ChannelAccountSerializer(serializers.ModelSerializer):
    credentials = serializers.CharField(write_only=True, required=False, allow_blank=True)
    has_credentials = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ChannelAccount
        fields = [
            'id',
            'channel',
            'name',
            'identifier',
            'widget_key',
            'is_active',
            'credentials',
            'has_credentials',
            'config_json',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'widget_key', 'has_credentials', 'created_at', 'updated_at']

    def get_has_credentials(self, obj) -> bool:
        return bool(obj.credentials_encrypted)

    def create(self, validated_data):
        creds = validated_data.pop('credentials', '')
        instance = super().create(validated_data)
        if creds:
            instance.set_credentials(creds)
            instance.save(update_fields=['credentials_encrypted'])
        return instance

    def update(self, instance, validated_data):
        creds = validated_data.pop('credentials', None)
        for attr, val in validated_data.items():
            setattr(instance, attr, val)
        if creds is not None:
            instance.set_credentials(creds)
        instance.save()
        return instance


class MessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = Message
        fields = [
            'id',
            'conversation',
            'sender_user',
            'direction',
            'body',
            'attachments_json',
            'external_message_id',
            'delivery_status',
            'sent_at',
        ]
        read_only_fields = ['id', 'sender_user', 'sent_at']


class ConversationSerializer(serializers.ModelSerializer):
    contact_name = serializers.SerializerMethodField(read_only=True)
    messages = MessageSerializer(many=True, read_only=True)

    class Meta:
        model = Conversation
        fields = [
            'id',
            'channel_account',
            'channel',
            'external_thread_id',
            'contact',
            'contact_name',
            'deal',
            'assigned_to',
            'subject',
            'status',
            'unread_count',
            'last_message_preview',
            'last_message_at',
            'messages',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'unread_count', 'last_message_preview', 'last_message_at', 'created_at', 'updated_at']

    def get_contact_name(self, obj) -> str:
        return str(obj.contact) if obj.contact_id else ''


class ConversationListSerializer(serializers.ModelSerializer):
    contact_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Conversation
        fields = [
            'id',
            'channel',
            'contact',
            'contact_name',
            'deal',
            'assigned_to',
            'subject',
            'status',
            'unread_count',
            'last_message_preview',
            'last_message_at',
        ]

    def get_contact_name(self, obj) -> str:
        return str(obj.contact) if obj.contact_id else ''


class SLAPolicySerializer(serializers.ModelSerializer):
    class Meta:
        model = SLAPolicy
        fields = [
            'id',
            'name',
            'priority',
            'first_response_minutes',
            'resolution_minutes',
            'is_default',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']


class TicketSerializer(serializers.ModelSerializer):
    contact_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Ticket
        fields = [
            'id',
            'ticket_number',
            'account',
            'contact',
            'contact_name',
            'conversation',
            'assigned_to',
            'subject',
            'description',
            'priority',
            'status',
            'first_response_due_at',
            'resolution_due_at',
            'first_responded_at',
            'resolved_at',
            'sla_breached',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'ticket_number',
            'first_response_due_at',
            'resolution_due_at',
            'first_responded_at',
            'resolved_at',
            'sla_breached',
            'created_at',
            'updated_at',
        ]

    def get_contact_name(self, obj) -> str:
        return str(obj.contact) if obj.contact_id else ''


class TicketCommentSerializer(serializers.ModelSerializer):
    author_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = TicketComment
        fields = [
            'id',
            'ticket',
            'author_user',
            'author_contact',
            'author_name',
            'body',
            'is_internal',
            'created_at',
        ]
        read_only_fields = ['id', 'ticket', 'author_user', 'author_contact', 'author_name', 'created_at']

    def get_author_name(self, obj) -> str:
        if obj.author_user_id:
            return obj.author_user.get_full_name() or obj.author_user.username
        if obj.author_contact_id:
            return str(obj.author_contact)
        return 'System'


class KBArticleSerializer(serializers.ModelSerializer):
    class Meta:
        model = KBArticle
        fields = [
            'id',
            'title',
            'slug',
            'category',
            'body',
            'is_public',
            'created_by',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at']
