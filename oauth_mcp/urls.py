from django.urls import path
from .views import (
    ConnectorTokenListCreateView,
    ConnectorTokenRevokeView,
    MCPToolAuditView,
    OAuthAuthorizeView,
    TokenIntrospectView,
)

urlpatterns = [
    path('authorize/', OAuthAuthorizeView.as_view(), name='api-oauth-authorize'),
    path('introspect/', TokenIntrospectView.as_view(), name='mcp-token-introspect'),
    path('audit/', MCPToolAuditView.as_view(), name='mcp-tool-audit'),
    path('tokens/', ConnectorTokenListCreateView.as_view(), name='mcp-token-list-create'),
    path('tokens/<uuid:pk>/', ConnectorTokenRevokeView.as_view(), name='mcp-token-revoke'),
]
