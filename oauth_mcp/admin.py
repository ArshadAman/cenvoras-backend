from django.contrib import admin
from .models import OAuthClient, ScopedAccessToken, MCPToolCallLog


@admin.register(OAuthClient)
class OAuthClientAdmin(admin.ModelAdmin):
    list_display = ('client_name', 'client_id', 'is_public', 'is_cimd', 'created_at')
    search_fields = ('client_name', 'client_id')


@admin.register(ScopedAccessToken)
class ScopedAccessTokenAdmin(admin.ModelAdmin):
    list_display = ('name', 'user', 'token_type', 'token_prefix', 'revoked_at', 'expires_at', 'last_used_at')
    list_filter = ('token_type', 'revoked_at')
    search_fields = ('name', 'token_prefix', 'user__email')


@admin.register(MCPToolCallLog)
class MCPToolCallLogAdmin(admin.ModelAdmin):
    list_display = ('tool_name', 'user', 'client_name', 'status', 'duration_ms', 'created_at')
    list_filter = ('status', 'tool_name')
    search_fields = ('tool_name', 'client_name', 'user__email')
