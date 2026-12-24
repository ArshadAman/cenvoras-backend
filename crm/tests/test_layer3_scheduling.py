from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from crm.models_core import Contact
from crm.models_scheduling import BookingRule, Resource

User = get_user_model()


class Layer3SchedulingTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.tenant = User.objects.create_user(
            username='crm_l3_owner',
            email='owner@l3.test',
            password='TestPassword123!',
            role='admin',
        )
        self.teammate = User.objects.create_user(
            username='crm_l3_crew',
            email='crew@l3.test',
            password='TestPassword123!',
            role='salesman',
            parent=self.tenant,
        )
        self.rule = BookingRule.objects.create(
            tenant=self.tenant,
            name='Discovery Call',
            slug='discovery-l3',
            duration_minutes=30,
        )
        self.resource = Resource.objects.create(
            tenant=self.tenant,
            name='Camera Kit A',
            resource_type='equipment',
        )

    def test_public_booking_creates_contact_and_blocks_overlap(self):
        start = (timezone.now() + timedelta(days=1)).replace(microsecond=0)
        r1 = self.client.post(
            '/api/crm/public/book/discovery-l3/reserve/',
            {
                'guest_name': 'Neha Verma',
                'guest_email': 'neha@client.test',
                'start_at': start.isoformat(),
            },
            format='json',
        )
        self.assertEqual(r1.status_code, 201)
        self.assertTrue(Contact.objects.filter(tenant=self.tenant, email='neha@client.test').exists())

        # Overlapping slot is rejected with 409
        r2 = self.client.post(
            '/api/crm/public/book/discovery-l3/reserve/',
            {
                'guest_name': 'Another Guest',
                'guest_email': 'other@client.test',
                'start_at': (start + timedelta(minutes=15)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(r2.status_code, 409)

    @patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True})
    def test_resource_conflict_and_open_shift_claiming(self, _mock_ent):
        self.client.force_authenticate(user=self.tenant)
        start = (timezone.now() + timedelta(days=2)).replace(microsecond=0)
        end = start + timedelta(hours=2)

        res = self.client.post(
            '/api/crm/scheduling/reservations/',
            {
                'resource': str(self.resource.id),
                'title': 'Shoot Shift',
                'start_at': start.isoformat(),
                'end_at': end.isoformat(),
                'status': 'open_shift',
            },
            format='json',
        )
        self.assertEqual(res.status_code, 201)
        res_id = res.data['id']

        # Double booking same resource rejects with 409
        conflict = self.client.post(
            '/api/crm/scheduling/reservations/',
            {
                'resource': str(self.resource.id),
                'title': 'Overlapping Shoot',
                'start_at': (start + timedelta(minutes=30)).isoformat(),
                'end_at': (end + timedelta(minutes=30)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(conflict.status_code, 409)

        # Teammate claims the open shift once; second claim returns 409
        self.client.force_authenticate(user=self.teammate)
        c1 = self.client.post(f'/api/crm/scheduling/reservations/{res_id}/claim/')
        self.assertEqual(c1.status_code, 200)
        self.assertEqual(c1.data['status'], 'reserved')

        c2 = self.client.post(f'/api/crm/scheduling/reservations/{res_id}/claim/')
        self.assertEqual(c2.status_code, 409)
