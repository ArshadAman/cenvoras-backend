from django.urls import include, path
from rest_framework.routers import DefaultRouter

from lead_ops.views import (
    EmployeeGroupViewSet,
    LeadCampaignViewSet,
    LeadViewSet,
    MyLeadOpsView,
)

router = DefaultRouter()
router.register(r'groups', EmployeeGroupViewSet, basename='lead-ops-group')
router.register(r'campaigns', LeadCampaignViewSet, basename='lead-ops-campaign')
router.register(r'leads', LeadViewSet, basename='lead-ops-lead')

urlpatterns = [
    path('my-portal/', MyLeadOpsView.as_view(), name='lead-ops-my-portal'),
    path('', include(router.urls)),
]
