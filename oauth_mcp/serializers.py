from rest_framework import serializers

from .models import ALL_SCOPES, MCP_SCOPES, MCPToolCallLog, ScopedAccessToken


class ScopedTokenSerializer(serializers.ModelSerializer):
    client_name = serializers.SerializerMethodField()
    is_active = serializers.BooleanField(read_only=True)

    class Meta:
        model = ScopedAccessToken
        fields = [
            'id', 'name', 'token_type', 'token_prefix', 'client_name',
            'scopes', 'resource', 'is_active', 'expires_at',
            'revoked_at', 'last_used_at', 'created_at',
        ]
        read_only_fields = fields

    def get_client_name(self, obj):
        return obj.client.client_name if obj.client else obj.name


class CreateScopedApiKeySerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120)
    scopes = serializers.ListField(
        child=serializers.ChoiceField(choices=ALL_SCOPES),
        allow_empty=False,
    )
    expires_in_days = serializers.IntegerField(min_value=1, max_value=365, required=False, allow_null=True)


class MCPToolCallLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = MCPToolCallLog
        fields = [
            'id', 'client_name', 'tool_name', 'idempotency_key',
            'status', 'duration_ms', 'error_summary', 'created_at',
        ]
        read_only_fields = fields


class ScopeCatalogSerializer(serializers.Serializer):
    scope = serializers.CharField()
    description = serializers.CharField()

    @staticmethod
    def all_items():
        return [{'scope': k, 'description': v} for k, v in MCP_SCOPES.items()]
