from django.test import SimpleTestCase
from django.urls import resolve

from crm.templates_seeder import INDUSTRY_TEMPLATES
from crm.views_onboarding import ApplyTemplateSerializer


class OnboardingTemplatesTests(SimpleTestCase):
    def test_all_four_industry_templates_are_valid(self):
        expected = {
            'b2b_distribution',
            'real_estate',
            'software_agency',
            'digital_marketing',
            'general_b2b',
        }
        self.assertEqual(set(INDUSTRY_TEMPLATES.keys()), expected)
        for key, spec in INDUSTRY_TEMPLATES.items():
            stages = spec['stages']
            self.assertGreaterEqual(len(stages), 4, key)
            won_count = sum(1 for s in stages if s.get('is_won'))
            lost_count = sum(1 for s in stages if s.get('is_lost'))
            self.assertEqual(won_count, 1, key)
            self.assertEqual(lost_count, 1, key)
            for s in stages:
                self.assertTrue(0 <= s['win_probability'] <= 100, key)

    def test_apply_template_serializer_validates_choices(self):
        self.assertTrue(ApplyTemplateSerializer(data={'template': 'real_estate'}).is_valid())
        self.assertFalse(ApplyTemplateSerializer(data={'template': 'unknown'}).is_valid())

    def test_onboarding_routes_resolve(self):
        self.assertEqual(resolve('/api/crm/settings/').url_name, 'crm-settings')
        self.assertEqual(resolve('/api/crm/onboarding/apply-template/').url_name, 'crm-apply-template')
