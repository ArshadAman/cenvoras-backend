from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import filters, generics, permissions
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from cenvoras.pagination import StandardResultsSetPagination
from .filters import TECHNICAL_MODELS, AuditLogFilter
from .models import AuditLog
from .serializers import AuditLogSerializer


class AuditLogListView(generics.ListAPIView):
    serializer_class = AuditLogSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = StandardResultsSetPagination
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = AuditLogFilter
    search_fields = ['object_repr', 'object_id', 'user_email']
    ordering_fields = ['timestamp']

    def get_queryset(self):
        tenant = getattr(self.request.user, 'active_tenant', self.request.user)
        qs = (
            AuditLog.objects
            .filter(tenant=tenant)
            .select_related('user')
            .exclude(user_email='system')
            .order_by('-timestamp')
        )
        include_tech = str(self.request.query_params.get('include_technical', 'false')).lower() in ('true', '1', 'yes')
        # If user explicitly requested a technical model_name or category=accounting, still allow it if include_tech or explicit model_name
        explicit_model = (self.request.query_params.get('model_name') or '').strip()
        if not include_tech and not explicit_model:
            qs = qs.exclude(model_name__in=TECHNICAL_MODELS)
        return qs


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def audit_log_facets(request):
    """Return distinct actions, model_names, and user_emails for tenant filter dropdowns."""
    tenant = getattr(request.user, 'active_tenant', request.user)
    base = AuditLog.objects.filter(tenant=tenant).exclude(user_email='system')
    actions = list(base.values_list('action', flat=True).distinct().order_by('action'))
    model_names = list(base.values_list('model_name', flat=True).distinct().order_by('model_name'))
    users = [
        u for u in base.values_list('user_email', flat=True).distinct().order_by('user_email')
        if u
    ]
    return Response({
        'actions': actions,
        'model_names': model_names,
        'users': users,
    })
