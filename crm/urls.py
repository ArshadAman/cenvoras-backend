from django.urls import include, path
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter

from crm.views_analytics import (
    CRMRepLeaderboardAPIView,
    CRMRevenueForecastAPIView,
    CRMSmartDashboardAPIView,
)
from crm.views_billing import (
    AgencyInvoiceViewSet,
    AgencyQuoteViewSet,
    PublicQuoteDetailAPIView,
    PublicQuoteRespondAPIView,
)
from crm.views_core import AccountViewSet, ContactViewSet, CustomFieldDefinitionViewSet
from crm.views_engagement import (
    ActivityLogViewSet,
    CallScriptViewSet,
    LogOutreachAPIView,
    MessageTemplateViewSet,
    TaskViewSet,
)
from crm.views_forms import (
    ImportJobViewSet,
    PublicWebFormSchemaAPIView,
    PublicWebFormSubmitAPIView,
    WebFormViewSet,
    WebhookLeadIngestAPIView,
)
from crm.views_onboarding import ApplyIndustryTemplateAPIView, CRMSettingsAPIView
from crm.views_pipeline import ConvertLeadAPIView, DealViewSet, PipelineViewSet


@api_view(['GET'])
@permission_classes([AllowAny])
def crm_health(request):
    """Lightweight health check for the CRM API namespace."""
    return Response({'status': 'ok', 'service': 'crm'})


router = DefaultRouter()
router.register(r'custom-fields', CustomFieldDefinitionViewSet, basename='crm-custom-fields')
router.register(r'accounts', AccountViewSet, basename='crm-accounts')
router.register(r'contacts', ContactViewSet, basename='crm-contacts')
router.register(r'pipelines', PipelineViewSet, basename='crm-pipelines')
router.register(r'deals', DealViewSet, basename='crm-deals')
router.register(r'quotes', AgencyQuoteViewSet, basename='crm-quotes')
router.register(r'invoices', AgencyInvoiceViewSet, basename='crm-invoices')
router.register(r'activities', ActivityLogViewSet, basename='crm-activities')
router.register(r'tasks', TaskViewSet, basename='crm-tasks')
router.register(r'scripts', CallScriptViewSet, basename='crm-scripts')
router.register(r'templates', MessageTemplateViewSet, basename='crm-templates')
router.register(r'webforms', WebFormViewSet, basename='crm-webforms')
router.register(r'imports', ImportJobViewSet, basename='crm-imports')

urlpatterns = [
    path('health/', crm_health, name='crm-health'),
    path('settings/', CRMSettingsAPIView.as_view(), name='crm-settings'),
    path('onboarding/apply-template/', ApplyIndustryTemplateAPIView.as_view(), name='crm-apply-template'),
    path('leads/<uuid:lead_id>/convert/', ConvertLeadAPIView.as_view(), name='crm-lead-convert'),
    path('outreach/log/', LogOutreachAPIView.as_view(), name='crm-outreach-log'),
    path('public/forms/<slug:slug>/', PublicWebFormSchemaAPIView.as_view(), name='crm-public-form-schema'),
    path('public/forms/<slug:slug>/submit/', PublicWebFormSubmitAPIView.as_view(), name='crm-public-form-submit'),
    path('webhooks/leads/<str:token>/', WebhookLeadIngestAPIView.as_view(), name='crm-webhook-lead-ingest'),
    path('public/quotes/<str:public_token>/', PublicQuoteDetailAPIView.as_view(), name='crm-public-quote-detail'),
    path('public/quotes/<str:public_token>/respond/', PublicQuoteRespondAPIView.as_view(), name='crm-public-quote-respond'),
    path('analytics/overview/', CRMSmartDashboardAPIView.as_view(), name='crm-analytics-overview'),
    path('analytics/forecast/', CRMRevenueForecastAPIView.as_view(), name='crm-analytics-forecast'),
    path('analytics/leaderboard/', CRMRepLeaderboardAPIView.as_view(), name='crm-analytics-leaderboard'),
    path('', include(router.urls)),
]
