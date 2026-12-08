from django.urls import include, path
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter

from crm.views_core import AccountViewSet, ContactViewSet, CustomFieldDefinitionViewSet


@api_view(['GET'])
@permission_classes([AllowAny])
def crm_health(request):
    """Lightweight health check for the CRM API namespace."""
    return Response({'status': 'ok', 'service': 'crm'})


router = DefaultRouter()
router.register(r'custom-fields', CustomFieldDefinitionViewSet, basename='crm-custom-fields')
router.register(r'accounts', AccountViewSet, basename='crm-accounts')
router.register(r'contacts', ContactViewSet, basename='crm-contacts')

urlpatterns = [
    path('health/', crm_health, name='crm-health'),
    path('', include(router.urls)),
]
