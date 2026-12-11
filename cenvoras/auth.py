from rest_framework_simplejwt.authentication import JWTAuthentication


class CachedJWTAuthentication(JWTAuthentication):
    """
    Reuses the (user, validated_token) tuple attached by request middlewares
    so DRF views do not re-decode the JWT or re-query users_user per request.
    """

    def authenticate(self, request):
        raw_request = getattr(request, '_request', request)
        cached = getattr(raw_request, '_cached_jwt_auth', None)
        if cached is not None:
            return cached

        result = super().authenticate(request)
        if result is not None:
            raw_request._cached_jwt_auth = result
        return result
