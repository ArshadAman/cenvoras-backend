import os
import uuid

from django.core.files.storage import default_storage
from rest_framework import serializers, status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from crm.models import CRMSettings
from crm.permissions import IsCRMManagerOrAdmin
from crm.templates_seeder import (
    DEFAULT_TERMINOLOGY_LABELS,
    INDUSTRY_TEMPLATES,
    apply_industry_template,
)
from lead_ops.permissions import get_active_tenant

ALLOWED_BRANDING_LOGO_EXTS = {'.png', '.jpg', '.jpeg', '.webp', '.svg'}
MAX_BRANDING_LOGO_BYTES = 2 * 1024 * 1024  # 2 MB

DEFAULT_DOCUMENT_BRANDING = {
    'logo_url': '',
    'quote_prefix': 'QT-2026-',
    'invoice_prefix': 'INV-2026-',
    'default_terms': 'Payment due within 15 days of invoice date. Goods/services once billed are subject to local jurisdiction.',
    'show_hsn_sac': True,
    'show_discount_percent': True,
    'show_item_description': True,
}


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
            'terminology_labels',
            'document_branding',
            'updated_at',
        ]
        read_only_fields = ['id', 'updated_at']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['terminology_labels'] = {
            **DEFAULT_TERMINOLOGY_LABELS,
            **(instance.terminology_labels or {}),
        }
        data['document_branding'] = {
            **DEFAULT_DOCUMENT_BRANDING,
            **(instance.document_branding or {}),
        }
        return data

    def validate_terminology_labels(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError('Must be an object mapping label keys to strings.')
        cleaned = {}
        for k, v in value.items():
            if k not in DEFAULT_TERMINOLOGY_LABELS:
                continue
            label = str(v).strip()[:40]
            if label:
                cleaned[k] = label
        return cleaned

    def validate_document_branding(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError('Must be an object.')
        existing = self.instance.document_branding if self.instance else {}
        merged = {**DEFAULT_DOCUMENT_BRANDING, **(existing or {})}
        for key in ('logo_url', 'quote_prefix', 'invoice_prefix', 'default_terms'):
            if key in value:
                merged[key] = str(value[key] or '').strip()
        for key in ('show_hsn_sac', 'show_discount_percent', 'show_item_description'):
            if key in value:
                merged[key] = bool(value[key])
        return merged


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


class CRMBrandingLogoUploadAPIView(APIView):
    """Upload a white-label logo for quotes/invoices using Django default storage."""

    permission_classes = [IsCRMManagerOrAdmin]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        uploaded = request.FILES.get('logo')
        if not uploaded:
            return Response(
                {'detail': 'No logo file provided under field "logo".'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        ext = os.path.splitext(uploaded.name or '')[1].lower()
        if ext not in ALLOWED_BRANDING_LOGO_EXTS:
            return Response(
                {'detail': f'Unsupported file type. Allowed: {", ".join(sorted(ALLOWED_BRANDING_LOGO_EXTS))}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if uploaded.size > MAX_BRANDING_LOGO_BYTES:
            return Response(
                {'detail': 'Logo file must be 2 MB or smaller.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        tenant = get_active_tenant(request.user)
        path = default_storage.save(f'crm_branding/{tenant.id}/{uuid.uuid4().hex}{ext}', uploaded)
        logo_url = default_storage.url(path)

        obj, _ = CRMSettings.objects.get_or_create(tenant=tenant)
        branding = {**DEFAULT_DOCUMENT_BRANDING, **(obj.document_branding or {})}
        branding['logo_url'] = logo_url
        obj.document_branding = branding
        obj.save(update_fields=['document_branding', 'updated_at'])

        return Response({'logo_url': logo_url, 'document_branding': branding}, status=status.HTTP_201_CREATED)


class ApplyIndustryTemplateAPIView(APIView):
    permission_classes = [IsCRMManagerOrAdmin]

    def post(self, request):
        ser = ApplyTemplateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        tenant = get_active_tenant(request.user)
        result = apply_industry_template(tenant, ser.validated_data['template'])
        return Response(result, status=status.HTTP_201_CREATED)
