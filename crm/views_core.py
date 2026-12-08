from decimal import Decimal

from django.db import transaction
from django.db.models import Count, DecimalField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from crm.models import (
    Account,
    ActivityLog,
    AgencyInvoice,
    AgencyQuote,
    Contact,
    CustomFieldDefinition,
    Deal,
    Task,
)
from crm.permissions import IsCRMManagerOrAdmin, IsCRMTenantMember
from crm.serializers_core import (
    AccountSerializer,
    ContactSerializer,
    CustomFieldDefinitionSerializer,
    MergeRecordsSerializer,
)
from lead_ops.permissions import get_active_tenant


class CustomFieldDefinitionViewSet(viewsets.ModelViewSet):
    serializer_class = CustomFieldDefinitionSerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        qs = CustomFieldDefinition.objects.filter(tenant=tenant)
        entity_type = self.request.query_params.get('entity_type')
        if entity_type:
            qs = qs.filter(entity_type=entity_type)
        return qs

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        serializer.save(tenant=tenant)


class AccountViewSet(viewsets.ModelViewSet):
    serializer_class = AccountSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        open_deals_sq = (
            Deal.objects.filter(
                tenant=tenant,
                account_id=OuterRef('pk'),
                is_deleted=False,
                status='open',
            )
            .values('account_id')
            .annotate(c=Count('id'))
            .values('c')[:1]
        )
        open_value_sq = (
            Deal.objects.filter(
                tenant=tenant,
                account_id=OuterRef('pk'),
                is_deleted=False,
                status='open',
            )
            .values('account_id')
            .annotate(v=Sum('value'))
            .values('v')[:1]
        )
        contacts_sq = (
            Contact.objects.filter(
                tenant=tenant,
                account_id=OuterRef('pk'),
                is_deleted=False,
            )
            .values('account_id')
            .annotate(c=Count('id'))
            .values('c')[:1]
        )
        qs = (
            Account.objects.filter(tenant=tenant, is_deleted=False)
            .select_related('owner')
            .annotate(
                open_deals_count=Coalesce(Subquery(open_deals_sq), Value(0)),
                open_deals_value=Coalesce(
                    Subquery(open_value_sq, output_field=DecimalField(max_digits=14, decimal_places=2)),
                    Value(Decimal('0.00')),
                ),
                contacts_count=Coalesce(Subquery(contacts_sq), Value(0)),
            )
        )
        search = (self.request.query_params.get('search') or '').strip()
        if search:
            qs = qs.filter(
                Q(name__icontains=search)
                | Q(industry__icontains=search)
                | Q(phone__icontains=search)
                | Q(email__icontains=search)
                | Q(gstin__icontains=search)
            )
        return qs

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        owner = serializer.validated_data.get('owner') or self.request.user
        serializer.save(tenant=tenant, owner=owner)

    def perform_destroy(self, instance):
        instance.is_deleted = True
        instance.save(update_fields=['is_deleted', 'updated_at'])

    @action(detail=False, methods=['post'])
    def merge(self, request):
        ser = MergeRecordsSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        tenant = get_active_tenant(request.user)

        with transaction.atomic():
            source = get_object_or_404(
                Account.objects.select_for_update(),
                id=ser.validated_data['source_id'],
                tenant=tenant,
                is_deleted=False,
            )
            target = get_object_or_404(
                Account.objects.select_for_update(),
                id=ser.validated_data['target_id'],
                tenant=tenant,
                is_deleted=False,
            )
            Contact.objects.filter(tenant=tenant, account=source).update(account=target)
            Deal.objects.filter(tenant=tenant, account=source).update(account=target)
            Task.objects.filter(tenant=tenant, account=source).update(account=target)
            ActivityLog.objects.filter(tenant=tenant, account=source).update(account=target)
            AgencyQuote.objects.filter(tenant=tenant, account=source).update(account=target)
            AgencyInvoice.objects.filter(tenant=tenant, account=source).update(account=target)

            for field in ('industry', 'website', 'phone', 'email', 'gstin', 'address', 'city', 'state'):
                if not getattr(target, field) and getattr(source, field):
                    setattr(target, field, getattr(source, field))
            target.save()

            source.is_deleted = True
            source.save(update_fields=['is_deleted', 'updated_at'])

        return Response({'merged_into': str(target.id), 'archived': str(source.id)}, status=status.HTTP_200_OK)


class ContactViewSet(viewsets.ModelViewSet):
    serializer_class = ContactSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        tenant = get_active_tenant(self.request.user)
        open_deals_sq = (
            Deal.objects.filter(
                tenant=tenant,
                primary_contact_id=OuterRef('pk'),
                is_deleted=False,
                status='open',
            )
            .values('primary_contact_id')
            .annotate(c=Count('id'))
            .values('c')[:1]
        )
        open_value_sq = (
            Deal.objects.filter(
                tenant=tenant,
                primary_contact_id=OuterRef('pk'),
                is_deleted=False,
                status='open',
            )
            .values('primary_contact_id')
            .annotate(v=Sum('value'))
            .values('v')[:1]
        )
        qs = (
            Contact.objects.filter(tenant=tenant, is_deleted=False)
            .select_related('account', 'owner')
            .annotate(
                open_deals_count=Coalesce(Subquery(open_deals_sq), Value(0)),
                open_deals_value=Coalesce(
                    Subquery(open_value_sq, output_field=DecimalField(max_digits=14, decimal_places=2)),
                    Value(Decimal('0.00')),
                ),
            )
        )
        account_id = self.request.query_params.get('account')
        if account_id:
            qs = qs.filter(account_id=account_id)
        search = (self.request.query_params.get('search') or '').strip()
        if search:
            qs = qs.filter(
                Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(email__icontains=search)
                | Q(phone__icontains=search)
                | Q(normalized_phone__icontains=search)
                | Q(designation__icontains=search)
                | Q(account__name__icontains=search)
            )
        return qs

    def perform_create(self, serializer):
        tenant = get_active_tenant(self.request.user)
        owner = serializer.validated_data.get('owner') or self.request.user
        serializer.save(tenant=tenant, owner=owner)

    def perform_destroy(self, instance):
        instance.is_deleted = True
        instance.save(update_fields=['is_deleted', 'updated_at'])

    @action(detail=False, methods=['post'])
    def merge(self, request):
        ser = MergeRecordsSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        tenant = get_active_tenant(request.user)

        with transaction.atomic():
            source = get_object_or_404(
                Contact.objects.select_for_update(),
                id=ser.validated_data['source_id'],
                tenant=tenant,
                is_deleted=False,
            )
            target = get_object_or_404(
                Contact.objects.select_for_update(),
                id=ser.validated_data['target_id'],
                tenant=tenant,
                is_deleted=False,
            )
            Deal.objects.filter(tenant=tenant, primary_contact=source).update(primary_contact=target)
            Task.objects.filter(tenant=tenant, contact=source).update(contact=target)
            ActivityLog.objects.filter(tenant=tenant, contact=source).update(contact=target)
            AgencyQuote.objects.filter(tenant=tenant, contact=source).update(contact=target)
            AgencyInvoice.objects.filter(tenant=tenant, contact=source).update(contact=target)

            for field in ('last_name', 'email', 'phone', 'whatsapp_number', 'designation'):
                if not getattr(target, field) and getattr(source, field):
                    setattr(target, field, getattr(source, field))
            if not target.account_id and source.account_id:
                target.account_id = source.account_id
            merged_tags = list(dict.fromkeys((target.tags or []) + (source.tags or [])))
            target.tags = merged_tags
            target.save()

            source.is_deleted = True
            source.save(update_fields=['is_deleted', 'updated_at'])

        return Response({'merged_into': str(target.id), 'archived': str(source.id)}, status=status.HTTP_200_OK)
