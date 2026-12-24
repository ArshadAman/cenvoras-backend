from __future__ import annotations

from datetime import datetime, timedelta

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from crm.models_core import Contact
from crm.models_engagement import ActivityLog
from crm.models_scheduling import (
    Booking,
    BookingRule,
    CRMRolePrivacy,
    Resource,
    ResourceReservation,
)
from crm.permissions import IsCRMManagerOrAdmin, IsCRMTenantMember
from crm.serializers_scheduling import (
    BookingRuleSerializer,
    BookingSerializer,
    CRMRolePrivacySerializer,
    ResourceReservationSerializer,
    ResourceSerializer,
)
from lead_ops.permissions import get_active_tenant


class BookingRuleViewSet(viewsets.ModelViewSet):
    serializer_class = BookingRuleSerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        return BookingRule.objects.filter(tenant=get_active_tenant(self.request.user))

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))


class BookingViewSet(viewsets.ModelViewSet):
    serializer_class = BookingSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        return Booking.objects.filter(tenant=get_active_tenant(self.request.user)).select_related('rule', 'contact')

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))


class ResourceViewSet(viewsets.ModelViewSet):
    serializer_class = ResourceSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        return Resource.objects.filter(tenant=get_active_tenant(self.request.user))

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))


class ResourceReservationViewSet(viewsets.ModelViewSet):
    serializer_class = ResourceReservationSerializer
    permission_classes = [IsCRMTenantMember]

    def get_queryset(self):
        qs = ResourceReservation.objects.filter(
            tenant=get_active_tenant(self.request.user)
        ).select_related('resource', 'deal')
        res_status = self.request.query_params.get('status')
        if res_status:
            qs = qs.filter(status=res_status)
        return qs

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tenant = get_active_tenant(request.user)
        resource = serializer.validated_data['resource']
        if resource.tenant_id != tenant.id:
            return Response({'detail': 'Resource not found.'}, status=status.HTTP_404_NOT_FOUND)

        start_at = serializer.validated_data['start_at']
        end_at = serializer.validated_data['end_at']
        res_status = serializer.validated_data.get('status', 'reserved')

        if res_status != 'cancelled':
            conflict = ResourceReservation.objects.filter(
                tenant=tenant,
                resource=resource,
                status__in=['reserved', 'open_shift'],
                start_at__lt=end_at,
                end_at__gt=start_at,
            ).first()
            if conflict:
                return Response(
                    {
                        'detail': f'Conflict: {resource.name} is already booked from {conflict.start_at.isoformat()} to {conflict.end_at.isoformat()}.',
                        'conflict_id': str(conflict.id),
                    },
                    status=status.HTTP_409_CONFLICT,
                )

        reservation = serializer.save(tenant=tenant)
        return Response(self.get_serializer(reservation).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def claim(self, request, pk=None):
        """Atomic open-shift claiming: only one teammate can claim an open shift."""
        tenant = get_active_tenant(request.user)
        with transaction.atomic():
            res = get_object_or_404(
                ResourceReservation.objects.select_for_update(),
                id=pk,
                tenant=tenant,
            )
            if res.status != 'open_shift' or res.assigned_user_id is not None:
                return Response(
                    {'detail': 'This shift is no longer open for claiming.'},
                    status=status.HTTP_409_CONFLICT,
                )
            res.assigned_user = request.user
            res.status = 'reserved'
            res.save(update_fields=['assigned_user', 'status'])
        return Response(self.get_serializer(res).data)


class CRMRolePrivacyViewSet(viewsets.ModelViewSet):
    serializer_class = CRMRolePrivacySerializer
    permission_classes = [IsCRMManagerOrAdmin]

    def get_queryset(self):
        return CRMRolePrivacy.objects.filter(tenant=get_active_tenant(self.request.user))

    def perform_create(self, serializer):
        serializer.save(tenant=get_active_tenant(self.request.user))


class PublicBookingRuleAPIView(APIView):
    """Public booking page schema + already-reserved upcoming slots."""

    permission_classes = [permissions.AllowAny]

    def get(self, request, slug: str):
        rule = get_object_or_404(BookingRule, slug=slug, is_active=True)
        upcoming = Booking.objects.filter(
            rule=rule,
            status='confirmed',
            end_at__gte=timezone.now(),
        ).order_by('start_at')[:100]
        return Response(
            {
                'id': str(rule.id),
                'name': rule.name,
                'slug': rule.slug,
                'duration_minutes': rule.duration_minutes,
                'buffer_minutes': rule.buffer_minutes,
                'timezone_name': rule.timezone_name,
                'availability_json': rule.availability_json,
                'booked_slots': [
                    {'start_at': b.start_at.isoformat(), 'end_at': b.end_at.isoformat()}
                    for b in upcoming
                ],
            }
        )


class PublicBookingReserveAPIView(APIView):
    """Atomic public slot reservation: prevents overlapping bookings and creates Contact."""

    permission_classes = [permissions.AllowAny]

    def post(self, request, slug: str):
        rule = get_object_or_404(BookingRule, slug=slug, is_active=True)
        guest_name = (request.data.get('guest_name') or '').strip()
        guest_email = (request.data.get('guest_email') or '').strip()
        guest_phone = (request.data.get('guest_phone') or '').strip()
        raw_start = (request.data.get('start_at') or '').strip()

        if not guest_name or not guest_email or not raw_start:
            return Response(
                {'detail': 'guest_name, guest_email, and start_at are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        start_at = parse_datetime(raw_start)
        if not start_at:
            return Response({'detail': 'Invalid start_at ISO datetime.'}, status=status.HTTP_400_BAD_REQUEST)
        if timezone.is_naive(start_at):
            start_at = timezone.make_aware(start_at)
        end_at = start_at + timedelta(minutes=rule.duration_minutes)

        with transaction.atomic():
            conflict = Booking.objects.select_for_update().filter(
                rule=rule,
                status='confirmed',
                start_at__lt=end_at,
                end_at__gt=start_at,
            ).first()
            if conflict:
                return Response(
                    {'detail': 'This time slot is already booked.'},
                    status=status.HTTP_409_CONFLICT,
                )

            contact = Contact.objects.filter(tenant=rule.tenant, email__iexact=guest_email).first()
            if not contact:
                parts = guest_name.split(' ', 1)
                contact = Contact.objects.create(
                    tenant=rule.tenant,
                    first_name=parts[0],
                    last_name=parts[1] if len(parts) > 1 else '',
                    email=guest_email,
                    phone=guest_phone,
                    source='booking',
                )

            booking = Booking.objects.create(
                tenant=rule.tenant,
                rule=rule,
                contact=contact,
                guest_name=guest_name,
                guest_email=guest_email,
                guest_phone=guest_phone,
                notes=(request.data.get('notes') or '').strip(),
                start_at=start_at,
                end_at=end_at,
                status='confirmed',
            )
            ActivityLog.objects.create(
                tenant=rule.tenant,
                contact=contact,
                activity_type='note',
                subject=f'Booking confirmed: {rule.name}',
                body=f'{guest_name} booked {start_at.isoformat()}',
                metadata={'booking_id': str(booking.id)},
            )

        from crm.views_automations import dispatch_automation_event
        dispatch_automation_event(
            rule.tenant,
            'booking.confirmed',
            {'booking_id': str(booking.id), 'contact_id': str(contact.id)},
        )

        return Response(BookingSerializer(booking).data, status=status.HTTP_201_CREATED)
