from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from django.urls import resolve

from crm.permissions import has_crm_role_permission
from crm.serializers_core import (
    LOCKED_CORE_FIELD_KEYS,
    CustomFieldDefinitionSerializer,
)
from crm.templates_seeder import DEFAULT_TERMINOLOGY_LABELS, INDUSTRY_TEMPLATES
from crm.views_onboarding import (
    DEFAULT_DOCUMENT_BRANDING,
    ApplyTemplateSerializer,
    CRMSettingsSerializer,
)


class WhiteLabelCustomizationTests(SimpleTestCase):
    def test_b2b_distribution_preset_config(self):
        spec = INDUSTRY_TEMPLATES['b2b_distribution']
        self.assertIn('terminology_labels', spec)
        self.assertEqual(spec['terminology_labels']['deals'], 'Orders')
        self.assertEqual(spec['terminology_labels']['contacts'], 'Dealers')
        entity_types = {cf['entity_type'] for cf in spec['custom_fields']}
        self.assertIn('invoice', entity_types)
        self.assertTrue(ApplyTemplateSerializer(data={'template': 'b2b_distribution'}).is_valid())

    def test_locked_core_field_keys_rejected(self):
        for key in ('name', 'phone', 'deal_value', 'invoice_total'):
            self.assertIn(key, LOCKED_CORE_FIELD_KEYS)
            ser = CustomFieldDefinitionSerializer(data={
                'entity_type': 'deal',
                'key': key,
                'label': 'Test',
                'field_type': 'text',
            })
            self.assertFalse(ser.is_valid())
            self.assertIn('key', ser.errors)

    def test_custom_field_max_per_entity_enforced(self):
        fake_tenant = SimpleNamespace(id='tenant-1')
        fake_request = SimpleNamespace(user=SimpleNamespace(is_authenticated=True))
        ser = CustomFieldDefinitionSerializer(
            data={
                'entity_type': 'contact',
                'key': 'territory_code',
                'label': 'Territory Code',
                'field_type': 'text',
            },
            context={'request': fake_request},
        )
        with patch('crm.serializers_core.get_active_tenant', return_value=fake_tenant), \
             patch('crm.serializers_core.CustomFieldDefinition.objects.filter') as mock_filter:
            mock_filter.return_value.count.return_value = 20
            self.assertFalse(ser.is_valid())
            self.assertIn('entity_type', ser.errors)

    def test_settings_terminology_and_branding_validation(self):
        ser = CRMSettingsSerializer(
            data={
                'terminology_labels': {
                    'deals': 'Orders',
                    'contacts': 'Dealers',
                    'ignored_key': 'ShouldDrop',
                },
                'document_branding': {
                    'quote_prefix': 'QT-2026-',
                    'invoice_prefix': 'INV-2026-',
                    'show_hsn_sac': False,
                },
            },
            partial=True,
        )
        self.assertTrue(ser.is_valid(), ser.errors)
        self.assertEqual(ser.validated_data['terminology_labels'], {'deals': 'Orders', 'contacts': 'Dealers'})
        self.assertFalse(ser.validated_data['document_branding']['show_hsn_sac'])
        self.assertTrue(ser.validated_data['document_branding']['show_discount_percent'])
        self.assertIn('deals', DEFAULT_TERMINOLOGY_LABELS)
        self.assertIn('invoice_prefix', DEFAULT_DOCUMENT_BRANDING)

    def test_branding_logo_route_resolves(self):
        self.assertEqual(resolve('/api/crm/settings/branding-logo/').url_name, 'crm-branding-logo')

    def test_has_crm_role_permission_admin_bypass_and_policy_check(self):
        admin_user = SimpleNamespace(is_authenticated=True, role='admin')
        with patch('crm.permissions.is_admin_or_hr', return_value=True):
            self.assertTrue(has_crm_role_permission(admin_user, 'can_delete_records'))

        rep_user = SimpleNamespace(is_authenticated=True, role='salesman')
        fake_policy = SimpleNamespace(
            can_view_all_leads=False,
            can_export_data=True,
            can_delete_records=False,
            can_approve_discounts=False,
        )
        with patch('crm.permissions.is_admin_or_hr', return_value=False), \
             patch('crm.permissions.get_crm_role_policy', return_value=fake_policy):
            self.assertFalse(has_crm_role_permission(rep_user, 'can_view_all_leads'))
            self.assertTrue(has_crm_role_permission(rep_user, 'can_export_data'))
