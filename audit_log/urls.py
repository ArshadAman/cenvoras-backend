from django.urls import path
from .views import AuditLogListView, audit_log_facets

urlpatterns = [
    path('logs/', AuditLogListView.as_view(), name='audit-log-list'),
    path('logs/facets/', audit_log_facets, name='audit-log-facets'),
]
