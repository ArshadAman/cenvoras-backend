from django.urls import path
from .views import (
    AuthorizationServerMetadataView,
    DynamicClientRegistrationView,
    OAuthAuthorizeRedirectView,
    OAuthRevokeView,
    OAuthTokenView,
    ProtectedResourceMetadataView,
)

urlpatterns = [
    path('.well-known/oauth-protected-resource', ProtectedResourceMetadataView.as_view(), name='oauth-protected-resource'),
    path('.well-known/oauth-protected-resource/mcp', ProtectedResourceMetadataView.as_view(), name='oauth-protected-resource-mcp'),
    path('.well-known/oauth-authorization-server', AuthorizationServerMetadataView.as_view(), name='oauth-authorization-server'),
    path('.well-known/oauth-authorization-server/mcp', AuthorizationServerMetadataView.as_view(), name='oauth-authorization-server-mcp'),
    path('oauth/register', DynamicClientRegistrationView.as_view(), name='oauth-register'),
    path('oauth/authorize', OAuthAuthorizeRedirectView.as_view(), name='oauth-authorize-redirect'),
    path('oauth/token', OAuthTokenView.as_view(), name='oauth-token'),
    path('oauth/revoke', OAuthRevokeView.as_view(), name='oauth-revoke'),
]
