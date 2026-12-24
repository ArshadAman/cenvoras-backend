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
from crm.views_integrations import (
    MetaAdConnectionViewSet,
    MetaAdLevelInsightsAPIView,
    MetaAdListAPIView,
    MetaAdSetListAPIView,
    MetaAutomationRuleViewSet,
    MetaCampaignControlAPIView,
    MetaCampaignDuplicateAPIView,
    MetaConversionEventViewSet,
    MetaCustomAudienceViewSet,
    MetaInsightsCampaignsAPIView,
    MetaInsightsSummaryAPIView,
    MetaManagedCampaignListAPIView,
    MetaOAuthCallbackAPIView,
    MetaOAuthUrlAPIView,
    MetaPendingAssetsAPIView,
    MetaTargetingSearchAPIView,
    MetaWebhookAPIView,
    MetaWebhookEventViewSet,
)
from crm.views_onboarding import (
    ApplyIndustryTemplateAPIView,
    CRMBrandingLogoUploadAPIView,
    CRMSettingsAPIView,
)
from crm.views_pipeline import ConvertLeadAPIView, DealViewSet, PipelineViewSet
from crm.views_portal import (
    AssetCollectionViewSet,
    ClientApprovalViewSet,
    ClientPortalSettingsAPIView,
    DealExpenseViewSet,
    DealProfitReportAPIView,
    PaymentWebhookAPIView,
    PortalApprovalDecideAPIView,
    PortalRequestOTPAPIView,
    PortalSummaryAPIView,
    PortalTicketCreateAPIView,
    PortalTicketReplyAPIView,
    PortalVerifyOTPAPIView,
    PromoCodeViewSet,
    PublicInvoiceApplyPromoAPIView,
    PublicInvoiceCheckoutAPIView,
    PublicQuotePreviewTotalAPIView,
    PublicQuoteSignAPIView,
)
from crm.views_helpdesk import (
    ChannelAccountViewSet,
    ConversationViewSet,
    InboxWebhookAPIView,
    KBArticleViewSet,
    PublicKBListAPIView,
    PublicLiveChatMessageAPIView,
    SLAPolicyViewSet,
    SharedMetaInboxWebhookAPIView,
    TicketViewSet,
)
from crm.views_scheduling import (
    BookingRuleViewSet,
    BookingViewSet,
    CRMRolePrivacyViewSet,
    PublicBookingReserveAPIView,
    PublicBookingRuleAPIView,
    ResourceReservationViewSet,
    ResourceViewSet,
)
from crm.views_automations import (
    AutomationFlowViewSet,
    AutomationRunViewSet,
    EmailCampaignViewSet,
    ReferralRecordViewSet,
)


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
router.register(r'integrations/meta/connections', MetaAdConnectionViewSet, basename='crm-meta-connections')
router.register(r'integrations/meta/events', MetaWebhookEventViewSet, basename='crm-meta-events')
router.register(r'integrations/meta/capi-events', MetaConversionEventViewSet, basename='crm-meta-capi-events')
router.register(r'integrations/meta/audiences', MetaCustomAudienceViewSet, basename='crm-meta-audiences')
router.register(r'integrations/meta/rules', MetaAutomationRuleViewSet, basename='crm-meta-rules')
router.register(r'promo-codes', PromoCodeViewSet, basename='crm-promo-codes')
router.register(r'asset-collections', AssetCollectionViewSet, basename='crm-asset-collections')
router.register(r'approvals', ClientApprovalViewSet, basename='crm-approvals')
router.register(r'deal-expenses', DealExpenseViewSet, basename='crm-deal-expenses')
router.register(r'inbox/channels', ChannelAccountViewSet, basename='crm-inbox-channels')
router.register(r'inbox/conversations', ConversationViewSet, basename='crm-inbox-conversations')
router.register(r'helpdesk/sla-policies', SLAPolicyViewSet, basename='crm-helpdesk-sla')
router.register(r'helpdesk/tickets', TicketViewSet, basename='crm-helpdesk-tickets')
router.register(r'helpdesk/kb', KBArticleViewSet, basename='crm-helpdesk-kb')
router.register(r'scheduling/booking-rules', BookingRuleViewSet, basename='crm-booking-rules')
router.register(r'scheduling/bookings', BookingViewSet, basename='crm-bookings')
router.register(r'scheduling/resources', ResourceViewSet, basename='crm-resources')
router.register(r'scheduling/reservations', ResourceReservationViewSet, basename='crm-reservations')
router.register(r'settings/role-privacy', CRMRolePrivacyViewSet, basename='crm-role-privacy')
router.register(r'automations/flows', AutomationFlowViewSet, basename='crm-automation-flows')
router.register(r'automations/runs', AutomationRunViewSet, basename='crm-automation-runs')
router.register(r'campaigns/email', EmailCampaignViewSet, basename='crm-email-campaigns')
router.register(r'referrals', ReferralRecordViewSet, basename='crm-referrals')

urlpatterns = [
    path('health/', crm_health, name='crm-health'),
    path('settings/', CRMSettingsAPIView.as_view(), name='crm-settings'),
    path('settings/branding-logo/', CRMBrandingLogoUploadAPIView.as_view(), name='crm-branding-logo'),
    path('onboarding/apply-template/', ApplyIndustryTemplateAPIView.as_view(), name='crm-apply-template'),
    path('leads/<uuid:lead_id>/convert/', ConvertLeadAPIView.as_view(), name='crm-lead-convert'),
    path('outreach/log/', LogOutreachAPIView.as_view(), name='crm-outreach-log'),
    path('public/forms/<slug:slug>/', PublicWebFormSchemaAPIView.as_view(), name='crm-public-form-schema'),
    path('public/forms/<slug:slug>/submit/', PublicWebFormSubmitAPIView.as_view(), name='crm-public-form-submit'),
    path('webhooks/leads/<str:token>/', WebhookLeadIngestAPIView.as_view(), name='crm-webhook-lead-ingest'),
    path('public/quotes/<str:public_token>/', PublicQuoteDetailAPIView.as_view(), name='crm-public-quote-detail'),
    path('public/quotes/<str:public_token>/respond/', PublicQuoteRespondAPIView.as_view(), name='crm-public-quote-respond'),
    path('public/quotes/<str:public_token>/preview-total/', PublicQuotePreviewTotalAPIView.as_view(), name='crm-public-quote-preview-total'),
    path('public/quotes/<str:public_token>/sign/', PublicQuoteSignAPIView.as_view(), name='crm-public-quote-sign'),
    path('public/invoices/<uuid:invoice_id>/apply-promo/', PublicInvoiceApplyPromoAPIView.as_view(), name='crm-public-invoice-apply-promo'),
    path('public/invoices/<uuid:invoice_id>/checkout/', PublicInvoiceCheckoutAPIView.as_view(), name='crm-public-invoice-checkout'),
    path('portal/settings/', ClientPortalSettingsAPIView.as_view(), name='crm-portal-settings'),
    path('portal/<slug:slug>/request-otp/', PortalRequestOTPAPIView.as_view(), name='crm-portal-request-otp'),
    path('portal/<slug:slug>/verify-otp/', PortalVerifyOTPAPIView.as_view(), name='crm-portal-verify-otp'),
    path('portal/<slug:slug>/summary/', PortalSummaryAPIView.as_view(), name='crm-portal-summary'),
    path('portal/<slug:slug>/approvals/<uuid:approval_id>/decide/', PortalApprovalDecideAPIView.as_view(), name='crm-portal-approval-decide'),
    path('portal/<slug:slug>/tickets/', PortalTicketCreateAPIView.as_view(), name='crm-portal-ticket-create'),
    path('portal/<slug:slug>/tickets/<uuid:ticket_id>/reply/', PortalTicketReplyAPIView.as_view(), name='crm-portal-ticket-reply'),
    path('webhooks/payments/<str:provider>/<slug:tenant_slug>/', PaymentWebhookAPIView.as_view(), name='crm-payment-webhook'),
    path('webhooks/inbox/<str:channel>/<slug:tenant_slug>/', InboxWebhookAPIView.as_view(), name='crm-inbox-webhook'),
    path('webhooks/meta-inbox/', SharedMetaInboxWebhookAPIView.as_view(), name='crm-shared-meta-inbox-webhook'),
    path('public/chat/<str:widget_key>/message/', PublicLiveChatMessageAPIView.as_view(), name='crm-public-live-chat'),
    path('public/kb/<slug:portal_slug>/', PublicKBListAPIView.as_view(), name='crm-public-kb'),
    path('public/book/<slug:slug>/', PublicBookingRuleAPIView.as_view(), name='crm-public-booking-rule'),
    path('public/book/<slug:slug>/reserve/', PublicBookingReserveAPIView.as_view(), name='crm-public-booking-reserve'),
    path('analytics/deal-profit/', DealProfitReportAPIView.as_view(), name='crm-analytics-deal-profit'),
    path('analytics/overview/', CRMSmartDashboardAPIView.as_view(), name='crm-analytics-overview'),
    path('analytics/forecast/', CRMRevenueForecastAPIView.as_view(), name='crm-analytics-forecast'),
    path('analytics/leaderboard/', CRMRepLeaderboardAPIView.as_view(), name='crm-analytics-leaderboard'),
    path('integrations/meta/auth-url/', MetaOAuthUrlAPIView.as_view(), name='crm-meta-auth-url'),
    path('integrations/meta/callback/', MetaOAuthCallbackAPIView.as_view(), name='crm-meta-callback'),
    path('integrations/meta/pending-assets/', MetaPendingAssetsAPIView.as_view(), name='crm-meta-pending-assets'),
    path('integrations/meta/webhook/', MetaWebhookAPIView.as_view(), name='crm-meta-webhook'),
    path('integrations/meta/insights/', MetaInsightsSummaryAPIView.as_view(), name='crm-meta-insights'),
    path('integrations/meta/insights/campaigns/', MetaInsightsCampaignsAPIView.as_view(), name='crm-meta-insights-campaigns'),
    path('integrations/meta/insights/ads/', MetaAdLevelInsightsAPIView.as_view(), name='crm-meta-insights-ads'),
    path('integrations/meta/managed-campaigns/', MetaManagedCampaignListAPIView.as_view(), name='crm-meta-managed-campaigns'),
    path('integrations/meta/adsets/', MetaAdSetListAPIView.as_view(), name='crm-meta-adsets'),
    path('integrations/meta/ads/', MetaAdListAPIView.as_view(), name='crm-meta-ads'),
    path('integrations/meta/campaigns/<str:meta_campaign_id>/', MetaCampaignControlAPIView.as_view(), name='crm-meta-campaign-control'),
    path('integrations/meta/campaigns/<str:meta_campaign_id>/duplicate/', MetaCampaignDuplicateAPIView.as_view(), name='crm-meta-campaign-duplicate'),
    path('integrations/meta/targeting/search/', MetaTargetingSearchAPIView.as_view(), name='crm-meta-targeting-search'),
    path('', include(router.urls)),
]
