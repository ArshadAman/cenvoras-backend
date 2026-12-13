from django.urls import path
from .views import (
    AuthorizationServerMetadataView,
    DynamicClientRegistrationView,
    OAuthAuthorizeView,
    OAuthRevokeView,
    OAuthTokenView,
    ProtectedResourceMetadataView,
)

urlpatterns = [
    path('.well-known/oauth-protected-resource', ProtectedResourceMetadataView.as_view(), name='oauth-protected-resource'),
    path('.well-known/oauth-authorization-server', AuthorizationServerMetadataView.as_view(), name='oauth-authorization-server'),
    path('oauth/register', DynamicClientRegistrationView.as_view(), name='oauth-register'),
    path('oauth/authorize', OAuthAuthorizeView.as_view(), name='oauth-authorize'),
    path('oauth/token', OAuthTokenView.as_view(), name='oauth-token'),
    path('oauth/revoke', OAuthRevokeView.as_view(), name='oauth-revoke'),
]
