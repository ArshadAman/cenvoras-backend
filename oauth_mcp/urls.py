from django.urls import path
from .views import (
    ConnectorTokenListCreateView,
    ConnectorTokenRevokeView,
    MCPToolAuditView,
    TokenIntrospectView,
)

urlpatterns = [
    path('introspect/', TokenIntrospectView.as_view(), name='mcp-token-introspect'),
    path('audit/', MCPToolAuditView.as_view(), name='mcp-tool-audit'),
    path('tokens/', ConnectorTokenListCreateView.as_view(), name='mcp-token-list-create'),
    path('tokens/<uuid:pk>/', ConnectorTokenRevokeView.as_view(), name='mcp-token-revoke'),
]
