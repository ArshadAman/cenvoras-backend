from django.urls import path
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response


@api_view(['GET'])
@permission_classes([AllowAny])
def crm_health(request):
    """Lightweight health check for the CRM API namespace."""
    return Response({'status': 'ok', 'service': 'crm'})


urlpatterns = [
    path('health/', crm_health, name='crm-health'),
]
