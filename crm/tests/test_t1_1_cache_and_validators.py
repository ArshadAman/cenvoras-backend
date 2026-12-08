from unittest.mock import patch

from rest_framework.exceptions import ValidationError
from django.test import SimpleTestCase

from crm.cache import (
    custom_fields_cache_key,
    dashboard_cache_key,
    pipelines_cache_key,
    webform_cache_key,
)
from crm.validators import validate_custom_data


class CustomFieldValidatorTests(SimpleTestCase):
    SAMPLE_DEFS = [
        {
            'id': '1',
            'key': 'budget',
            'label': 'Budget',
            'field_type': 'currency',
            'options': [],
            'is_required': True,
            'show_in_list': True,
            'order': 1,
        },
        {
            'id': '2',
            'key': 'unit_type',
            'label': 'Unit Type',
            'field_type': 'select',
            'options': [{'value': '2bhk', 'label': '2 BHK'}, {'value': '3bhk', 'label': '3 BHK'}],
            'is_required': False,
            'show_in_list': True,
            'order': 2,
        },
        {
            'id': '3',
            'key': 'channels',
            'label': 'Channels',
            'field_type': 'multiselect',
            'options': ['meta', 'google', 'seo'],
            'is_required': False,
            'show_in_list': False,
            'order': 3,
        },
    ]

    @patch('crm.validators.get_cached_custom_fields', return_value=SAMPLE_DEFS)
    def test_valid_custom_data_normalizes_types(self, _mock):
        cleaned = validate_custom_data(
            'tenant-1',
            'deal',
            {'budget': '1500000', 'unit_type': '2bhk', 'channels': ['meta', 'seo']},
        )
        self.assertEqual(cleaned['budget'], 1500000.0)
        self.assertEqual(cleaned['unit_type'], '2bhk')
        self.assertEqual(cleaned['channels'], ['meta', 'seo'])

    @patch('crm.validators.get_cached_custom_fields', return_value=SAMPLE_DEFS)
    def test_missing_required_field_raises_validation_error(self, _mock):
        with self.assertRaises(ValidationError) as ctx:
            validate_custom_data('tenant-1', 'deal', {'unit_type': '2bhk'})
        self.assertIn('budget', ctx.exception.detail['custom_data'])

    @patch('crm.validators.get_cached_custom_fields', return_value=SAMPLE_DEFS)
    def test_invalid_select_option_raises_validation_error(self, _mock):
        with self.assertRaises(ValidationError) as ctx:
            validate_custom_data('tenant-1', 'deal', {'budget': 500, 'unit_type': 'penthouse'})
        self.assertIn('unit_type', ctx.exception.detail['custom_data'])


class CacheKeyFormatTests(SimpleTestCase):
    def test_cache_keys_are_tenant_scoped(self):
        self.assertEqual(pipelines_cache_key('t1'), 'cenvora:crm:tenant:t1:v1:pipelines')
        self.assertEqual(custom_fields_cache_key('t1', 'deal'), 'cenvora:crm:tenant:t1:v1:cf:deal')
        self.assertEqual(dashboard_cache_key('t1', '30d'), 'cenvora:crm:tenant:t1:v1:dash:30d')
        self.assertEqual(webform_cache_key('lead-form'), 'cenvora:crm_form:v1:lead-form')
