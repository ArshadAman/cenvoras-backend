from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from crm.models import CRMSettings
from crm.permissions import IsCRMManagerOrAdmin
from crm.templates_seeder import INDUSTRY_TEMPLATES, apply_industry_template
from lead_ops.permissions import get_active_tenant


class CRMSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = CRMSettings
        fields = [
            'id',
            'industry_template',
            'onboarding_completed',
            'default_currency',
            'rotten_deal_days_default',
            'auto_assign_round_robin',
            'updated_at',
        ]
        read_only_fields = ['id', 'updated_at']


class ApplyTemplateSerializer(serializers.Serializer):
    template = serializers.ChoiceField(choices=list(INDUSTRY_TEMPLATES.keys()))


class CRMSettingsAPIView(APIView):
    permission_classes = [IsCRMManagerOrAdmin]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        obj, _ = CRMSettings.objects.get_or_create(tenant=tenant)
        return Response(CRMSettingsSerializer(obj).data)

    def patch(self, request):
        tenant = get_active_tenant(request.user)
        obj, _ = CRMSettings.objects.get_or_create(tenant=tenant)
        ser = CRMSettingsSerializer(obj, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response(ser.data)


class ApplyIndustryTemplateAPIView(APIView):
    permission_classes = [IsCRMManagerOrAdmin]

    def post(self, request):
        ser = ApplyTemplateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        tenant = get_active_tenant(request.user)
        result = apply_industry_template(tenant, ser.validated_data['template'])
        return Response(result, status=status.HTTP_201_CREATED)
