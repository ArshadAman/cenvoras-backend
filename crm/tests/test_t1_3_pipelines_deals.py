from django.test import SimpleTestCase
from django.urls import resolve

from crm.serializers_pipeline import ConvertLeadSerializer, MoveDealStageSerializer


class PipelineAndDealTests(SimpleTestCase):
    def test_move_stage_serializer_accepts_uuid(self):
        ser = MoveDealStageSerializer(data={'stage_id': '11111111-1111-1111-1111-111111111111'})
        self.assertTrue(ser.is_valid(), ser.errors)

    def test_convert_lead_serializer_defaults(self):
        ser = ConvertLeadSerializer(data={})
        self.assertTrue(ser.is_valid(), ser.errors)
        self.assertTrue(ser.validated_data['create_account'])
        self.assertTrue(ser.validated_data['create_deal'])

    def test_pipeline_deal_and_convert_routes_resolve(self):
        uid = '11111111-1111-1111-1111-111111111111'
        self.assertEqual(resolve('/api/crm/pipelines/').url_name, 'crm-pipelines-list')
        self.assertEqual(resolve(f'/api/crm/pipelines/{uid}/stages/').url_name, 'crm-pipelines-stages')
        self.assertEqual(resolve('/api/crm/deals/').url_name, 'crm-deals-list')
        self.assertEqual(resolve(f'/api/crm/deals/{uid}/move-stage/').url_name, 'crm-deals-move-stage')
        self.assertEqual(resolve(f'/api/crm/leads/{uid}/convert/').url_name, 'crm-lead-convert')
