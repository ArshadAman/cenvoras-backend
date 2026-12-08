from django.test import SimpleTestCase
from django.urls import resolve

from crm.serializers_engagement import LogOutreachSerializer
from crm.template_utils import extract_template_variables, render_template_text


class ScriptsAndTemplatesTests(SimpleTestCase):
    def test_extract_and_render_template_variables(self):
        subject = 'Proposal for {{deal.title}}'
        body = 'Hi {{contact.first_name}}, from {{tenant.business_name}} ({{contact.first_name}})'
        vars_found = extract_template_variables(subject, body)
        self.assertEqual(vars_found, ['deal.title', 'contact.first_name', 'tenant.business_name'])

        rendered = render_template_text(
            body,
            {'contact': {'first_name': 'Aman'}, 'tenant': {'business_name': 'Cenvora Realty'}},
        )
        self.assertEqual(rendered, 'Hi Aman, from Cenvora Realty (Aman)')

    def test_log_outreach_serializer_validates_channels(self):
        self.assertTrue(LogOutreachSerializer(data={'channel': 'whatsapp', 'body': 'Hi'}).is_valid())
        self.assertTrue(LogOutreachSerializer(data={'channel': 'email', 'body': 'Hello'}).is_valid())
        self.assertFalse(LogOutreachSerializer(data={'channel': 'sms', 'body': 'Hello'}).is_valid())

    def test_script_template_and_outreach_routes_resolve(self):
        uid = '11111111-1111-1111-1111-111111111111'
        self.assertEqual(resolve('/api/crm/scripts/').url_name, 'crm-scripts-list')
        self.assertEqual(resolve('/api/crm/templates/').url_name, 'crm-templates-list')
        self.assertEqual(resolve(f'/api/crm/templates/{uid}/render-preview/').url_name, 'crm-templates-render-preview')
        self.assertEqual(resolve('/api/crm/outreach/log/').url_name, 'crm-outreach-log')
