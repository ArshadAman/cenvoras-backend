from datetime import datetime, timezone as dt_timezone
from uuid import UUID

from django.test import SimpleTestCase
from django.urls import resolve
from rest_framework.exceptions import ValidationError

from crm.views_engagement import decode_activity_cursor, encode_activity_cursor


class ActivityAndTaskTests(SimpleTestCase):
    def test_activity_cursor_roundtrip(self):
        dt = datetime(2026, 12, 8, 12, 30, 0, tzinfo=dt_timezone.utc)
        uid = UUID('11111111-1111-1111-1111-111111111111')
        encoded = encode_activity_cursor(dt, uid)
        decoded_dt, decoded_uid = decode_activity_cursor(encoded)
        self.assertEqual(decoded_dt, dt)
        self.assertEqual(decoded_uid, uid)

    def test_invalid_cursor_raises_validation_error(self):
        with self.assertRaises(ValidationError):
            decode_activity_cursor('bad-cursor')

    def test_activity_and_task_routes_resolve(self):
        uid = '11111111-1111-1111-1111-111111111111'
        self.assertEqual(resolve('/api/crm/activities/').url_name, 'crm-activities-list')
        self.assertEqual(resolve(f'/api/crm/activities/{uid}/toggle-pin/').url_name, 'crm-activities-toggle-pin')
        self.assertEqual(resolve('/api/crm/tasks/').url_name, 'crm-tasks-list')
        self.assertEqual(resolve('/api/crm/tasks/agenda/').url_name, 'crm-tasks-agenda')
        self.assertEqual(resolve(f'/api/crm/tasks/{uid}/complete/').url_name, 'crm-tasks-complete')
