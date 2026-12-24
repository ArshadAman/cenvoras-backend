import uuid

from django.conf import settings
from django.db import models


def default_availability_hours() -> dict:
    return {
        'mon': [['09:00', '18:00']],
        'tue': [['09:00', '18:00']],
        'wed': [['09:00', '18:00']],
        'thu': [['09:00', '18:00']],
        'fri': [['09:00', '18:00']],
        'sat': [],
        'sun': [],
    }


class BookingRule(models.Model):
    """Public availability booking rule (/book/:slug) creating Contacts & Bookings."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_booking_rules',
    )
    name = models.CharField(max_length=150)
    slug = models.SlugField(max_length=80, unique=True)
    duration_minutes = models.PositiveSmallIntegerField(default=30)
    buffer_minutes = models.PositiveSmallIntegerField(default=10)
    timezone_name = models.CharField(max_length=60, default='Asia/Kolkata')
    availability_json = models.JSONField(default=default_availability_hours, blank=True)
    host = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='hosted_crm_booking_rules',
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f"{self.name} (/{self.slug})"


class Booking(models.Model):
    """Confirmed time slot booked through a public BookingRule."""

    STATUS_CHOICES = [
        ('confirmed', 'Confirmed'),
        ('cancelled', 'Cancelled'),
        ('completed', 'Completed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_bookings',
    )
    rule = models.ForeignKey(
        BookingRule,
        on_delete=models.CASCADE,
        related_name='bookings',
    )
    contact = models.ForeignKey(
        'crm.Contact',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='bookings',
    )
    deal = models.ForeignKey(
        'crm.Deal',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='bookings',
    )
    guest_name = models.CharField(max_length=150)
    guest_email = models.EmailField()
    guest_phone = models.CharField(max_length=40, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    start_at = models.DateTimeField(db_index=True)
    end_at = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='confirmed')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['start_at']
        indexes = [
            models.Index(
                fields=['rule', 'status', 'start_at', 'end_at'],
                name='idx_crm_booking_overlap',
            ),
        ]

    def __str__(self):
        return f"{self.guest_name} @ {self.start_at}"


class Resource(models.Model):
    """Generalized bookable resource (crew role, room, vehicle, camera, or equipment)."""

    TYPE_CHOICES = [
        ('staff', 'Crew / Staff'),
        ('equipment', 'Equipment / Asset'),
        ('room', 'Room / Venue'),
        ('vehicle', 'Vehicle'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_resources',
    )
    name = models.CharField(max_length=150)
    resource_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='equipment')
    internal_cost_rate = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['resource_type', 'name']

    def __str__(self):
        return f"{self.name} ({self.resource_type})"


class ResourceReservation(models.Model):
    """Time-window reservation of a Resource (or open shift) with conflict detection."""

    STATUS_CHOICES = [
        ('reserved', 'Reserved'),
        ('open_shift', 'Open Shift (Claimable)'),
        ('cancelled', 'Cancelled'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_resource_reservations',
    )
    resource = models.ForeignKey(
        Resource,
        on_delete=models.CASCADE,
        related_name='reservations',
    )
    deal = models.ForeignKey(
        'crm.Deal',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='resource_reservations',
    )
    assigned_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='claimed_crm_reservations',
    )
    title = models.CharField(max_length=200)
    start_at = models.DateTimeField(db_index=True)
    end_at = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='reserved')
    notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['start_at']
        indexes = [
            models.Index(
                fields=['tenant', 'resource', 'status', 'start_at', 'end_at'],
                name='idx_crm_res_conflict',
            ),
        ]

    def __str__(self):
        return f"{self.resource.name}: {self.title}"


class CRMRolePrivacy(models.Model):
    """Field-level privacy flags per tenant & role (hide finance, cost, or contact PII)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='crm_role_privacy',
    )
    role_name = models.CharField(max_length=40)
    hide_finance = models.BooleanField(default=False)
    hide_cost = models.BooleanField(default=False)
    hide_contact_pii = models.BooleanField(default=False)
    can_view_all_leads = models.BooleanField(default=False)
    can_export_data = models.BooleanField(default=False)
    can_delete_records = models.BooleanField(default=False)
    can_approve_discounts = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['role_name']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'role_name'],
                name='uniq_crm_role_privacy',
            ),
        ]

    def __str__(self):
        return f"Privacy({self.role_name})"
