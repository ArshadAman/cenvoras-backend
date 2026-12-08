from django.test import SimpleTestCase
from django.urls import resolve

from crm.models import normalize_phone
from crm.serializers_core import MergeRecordsSerializer


class PhoneAndMergeTests(SimpleTestCase):
    def test_normalize_phone_strips_formatting(self):
        self.assertEqual(normalize_phone('+91 98765-43210'), '919876543210')
        self.assertEqual(normalize_phone(''), '')

    def test_merge_serializer_rejects_same_ids(self):
        uid = '11111111-1111-1111-1111-111111111111'
        ser = MergeRecordsSerializer(data={'source_id': uid, 'target_id': uid})
        self.assertFalse(ser.is_valid())

    def test_core_crm_routes_resolve(self):
        self.assertEqual(resolve('/api/crm/accounts/').url_name, 'crm-accounts-list')
        self.assertEqual(resolve('/api/crm/accounts/merge/').url_name, 'crm-accounts-merge')
        self.assertEqual(resolve('/api/crm/contacts/').url_name, 'crm-contacts-list')
        self.assertEqual(resolve('/api/crm/contacts/merge/').url_name, 'crm-contacts-merge')
        self.assertEqual(resolve('/api/crm/custom-fields/').url_name, 'crm-custom-fields-list')
