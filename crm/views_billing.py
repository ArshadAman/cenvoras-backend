from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from crm.billing_utils import render_agency_quote_pdf, split_gst_components
from crm.models import ActivityLog, AgencyQuote
from crm.permissions import IsCRMTenantMember
from crm.serializers_billing import (
    AgencyQuoteItemSerializer,
    AgencyQuoteSerializer,
    PublicQuoteResponseSerializer,
)
from lead_ops.permissions import get_active_tenant


class AgencyQuoteViewSet(viewsets.ModelViewSet):
    serializer_class = AgencyQuoteSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        qs = (
            AgencyQuote.objects.filter(tenant=tenant)
            .select_related('deal', 'account', 'contact', 'owner')
            .prefetch_related('items')
        )
        deal_id = self.request.query_params.get('deal')
        if deal_id:
            qs = qs.filter(deal_id=deal_id)
        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)
        return qs

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        owner = serializer.validated_data.get('owner') or self.request.user
        quote = serializer.save(tenant=tenant, owner=owner)
        ActivityLog.objects.create(
            tenant=tenant,
            actor=self.request.user,
            activity_type='quote',
            subject=f"Created quotation {quote.quote_number} ({quote.currency} {quote.total_amount})",
            deal=quote.deal,
            contact=quote.contact,
            account=quote.account,
        )

    @action(detail=True, methods=['post'], url_path='mark-sent')
    def mark_sent(self, request, pk=None):
        quote = self.get_object()
        if quote.status == 'draft':
            quote.status = 'sent'
            quote.save(update_fields=['status', 'updated_at'])
        return Response(AgencyQuoteSerializer(quote, context={'request': request}).data)

    @action(detail=True, methods=['get'])
    def pdf(self, request, pk=None):
        quote = self.get_object()
        pdf_bytes = render_agency_quote_pdf(quote)
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{quote.quote_number}.pdf"'
        return response


class PublicQuoteDetailAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'crm_public'

    def get(self, request, public_token):
        quote = get_object_or_404(
            AgencyQuote.objects.select_related('tenant', 'account', 'contact').prefetch_related('items'),
            public_token=public_token,
        )
        now = timezone.now()
        update_fields = []
        if not quote.viewed_at:
            quote.viewed_at = now
            update_fields.append('viewed_at')
        if quote.status in ('draft', 'sent'):
            quote.status = 'viewed'
            update_fields.append('status')
        if update_fields:
            quote.save(update_fields=update_fields + ['updated_at'])

        gst_split = split_gst_components(
            quote.tax_total,
            getattr(quote.tenant, 'state', ''),
            quote.place_of_supply,
        )
        return Response({
            'quote_number': quote.quote_number,
            'title': quote.title,
            'status': quote.status,
            'issue_date': quote.issue_date,
            'valid_until': quote.valid_until,
            'currency': quote.currency,
            'subtotal': quote.subtotal,
            'discount_amount': quote.discount_amount,
            'tax_total': quote.tax_total,
            'gst_split': gst_split,
            'total_amount': quote.total_amount,
            'terms_and_conditions': quote.terms_and_conditions,
            'business_name': getattr(quote.tenant, 'business_name', None) or quote.tenant.username,
            'business_gstin': getattr(quote.tenant, 'gstin', '') or '',
            'client_name': quote.account.name if quote.account_id else (str(quote.contact) if quote.contact_id else ''),
            'items': AgencyQuoteItemSerializer(quote.items.all(), many=True).data,
        })


class PublicQuoteRespondAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'crm_public'

    def post(self, request, public_token):
        ser = PublicQuoteResponseSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        action_val = ser.validated_data['action']
        note = ser.validated_data.get('note', '')

        with transaction.atomic():
            quote = get_object_or_404(
                AgencyQuote.objects.select_for_update(),
                public_token=public_token,
            )
            quote.status = 'accepted' if action_val == 'accept' else 'rejected'
            quote.responded_at = timezone.now()
            quote.client_response_note = note
            quote.save(update_fields=['status', 'responded_at', 'client_response_note', 'updated_at'])

            ActivityLog.objects.create(
                tenant=quote.tenant,
                activity_type='quote',
                subject=f"Client {quote.status} quotation {quote.quote_number}",
                body=note,
                deal=quote.deal,
                contact=quote.contact,
                account=quote.account,
            )

        return Response(
            {'quote_number': quote.quote_number, 'status': quote.status, 'responded_at': quote.responded_at},
            status=status.HTTP_200_OK,
        )
