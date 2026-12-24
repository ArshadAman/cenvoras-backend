import secrets

from django.shortcuts import get_object_or_404
from django.utils.text import slugify
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from crm.cache import get_cached_webform_schema
from crm.models import ActivityLog, ImportJob, WebForm
from crm.permissions import IsCRMManagerOrAdmin, IsCRMTenantMember
from crm.serializers_forms import (
    ImportJobSerializer,
    PublicWebFormSubmitSerializer,
    WebFormSerializer,
)
from crm.tasks import ingest_webhook_lead_task, process_bulk_lead_import
from lead_ops.permissions import get_active_tenant


class WebFormViewSet(viewsets.ModelViewSet):
    serializer_class = WebFormSerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        return WebForm.objects.filter(tenant=tenant).select_related(
            'target_campaign',
            'target_pipeline',
            'assign_to_group',
        )

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        slug = serializer.validated_data.get('slug')
        if not slug:
            base = slugify(serializer.validated_data.get('name', 'form')) or 'form'
            slug = f"{base}-{secrets.token_hex(3)}"
        serializer.save(tenant=tenant, slug=slug)

    @action(detail=True, methods=['get'], url_path='submissions')
    def submissions(self, request, pk=None):
        form = self.get_object()
        logs = (
            ActivityLog.objects.filter(
                tenant=form.tenant,
                activity_type='system',
                metadata__form_id=str(form.id),
            )
            .select_related('contact', 'deal', 'lead')
            .order_by('-created_at')[:50]
        )
        rows = []
        for l in logs:
            submitted = dict((l.metadata or {}).get('data') or {})
            if not submitted:
                if l.lead_id:
                    submitted = {
                        'name': l.lead.name,
                        'phone': l.lead.phone,
                        'email': l.lead.email,
                        'company': l.lead.company,
                    }
                    if isinstance(l.lead.metadata, dict) and l.lead.metadata.get('raw'):
                        submitted.update(l.lead.metadata['raw'])
                elif l.contact_id:
                    submitted = {
                        'name': str(l.contact),
                        'phone': l.contact.phone,
                        'email': l.contact.email,
                    }
            rows.append({
                'id': str(l.id),
                'subject': l.subject,
                'created_at': l.created_at,
                'metadata': l.metadata,
                'submitted_data': {k: v for k, v in submitted.items() if v not in (None, '')},
                'contact': str(l.contact_id) if l.contact_id else None,
                'deal': str(l.deal_id) if l.deal_id else None,
                'lead': str(l.lead_id) if l.lead_id else None,
            })
        return Response(rows)

    @action(detail=True, methods=['post'], url_path='test-submit')
    def test_submit(self, request, pk=None):
        form = self.get_object()
        sample_payload = {
            'data': request.data.get('data') or {
                'name': 'QA Test Lead',
                'phone': '+91 9000000001',
                'email': 'qa-test@example.com',
                'company': 'QA Test Co',
            },
            'utm': {'source': 'webform_test', 'is_test': True},
        }
        result = ingest_webhook_lead_task(sample_payload, str(form.id), '127.0.0.1')
        return Response({'form_id': str(form.id), 'result': result}, status=status.HTTP_200_OK)


class PublicWebFormSchemaAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'crm_public'

    def get(self, request, slug):
        schema = get_cached_webform_schema(slug)
        if not schema:
            return Response({'detail': 'Form not found.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(schema, status=status.HTTP_200_OK)


class PublicWebFormSubmitAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'crm_public'

    def post(self, request, slug):
        ser = PublicWebFormSubmitSerializer(data=request.data)
        ser.is_valid(raise_exception=True)

        # Silent honeypot drop for bots
        if ser.validated_data.get('_hp'):
            return Response({'status': 'accepted'}, status=status.HTTP_200_OK)

        form = get_object_or_404(WebForm.objects.only('id', 'thank_you_message', 'redirect_url'), slug=slug, is_active=True)
        source_ip = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip() or request.META.get('REMOTE_ADDR', '')

        payload = {'data': ser.validated_data['data'], 'utm': ser.validated_data['utm']}
        try:
            result = ingest_webhook_lead_task(payload, str(form.id), source_ip)
        except Exception as exc:
            return Response(
                {'detail': f'Could not save submission: {exc}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        return Response(
            {
                'status': 'accepted',
                'result': result,
                'thank_you_message': form.thank_you_message,
                'redirect_url': form.redirect_url,
            },
            status=status.HTTP_201_CREATED,
        )


class WebhookLeadIngestAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'crm_public'

    def post(self, request, token):
        form = get_object_or_404(WebForm.objects.only('id'), webhook_token=token, is_active=True)
        source_ip = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip() or request.META.get('REMOTE_ADDR', '')
        payload = request.data if isinstance(request.data, dict) else {}
        ingest_webhook_lead_task.delay(payload, str(form.id), source_ip)
        return Response({'status': 'accepted'}, status=status.HTTP_202_ACCEPTED)


class ImportJobViewSet(viewsets.ModelViewSet):
    serializer_class = ImportJobSerializer
    permission_classes = [IsCRMTenantMember]
    http_method_names = ['get', 'post', 'head', 'options']

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        return ImportJob.objects.filter(tenant=tenant)

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        job = serializer.save(tenant=tenant, created_by=self.request.user)
        process_bulk_lead_import.delay(str(job.id))
