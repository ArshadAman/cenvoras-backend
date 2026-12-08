from decimal import Decimal

from django.test import SimpleTestCase
from django.urls import resolve

from crm.billing_utils import compute_document_totals, split_gst_components
from crm.serializers_billing import PublicQuoteResponseSerializer


class AgencyQuoteTests(SimpleTestCase):
    def test_document_totals_with_discount_and_gst(self):
        totals = compute_document_totals([
            {'quantity': 2, 'unit_price': 10000, 'discount_percent': 10, 'gst_rate': 18},
            {'quantity': 1, 'unit_price': 5000, 'discount_percent': 0, 'gst_rate': 18},
        ])
        # Line 1: 20000 - 2000 = 18000, GST = 3240, Total = 21240
        # Line 2: 5000, GST = 900, Total = 5900
        self.assertEqual(totals['subtotal'], Decimal('23000.00'))
        self.assertEqual(totals['discount_amount'], Decimal('2000.00'))
        self.assertEqual(totals['tax_total'], Decimal('4140.00'))
        self.assertEqual(totals['total_amount'], Decimal('27140.00'))

    def test_gst_split_intra_vs_inter_state(self):
        intra = split_gst_components(Decimal('1800.00'), 'Maharashtra', 'Maharashtra')
        self.assertEqual(intra['cgst'], Decimal('900.00'))
        self.assertEqual(intra['sgst'], Decimal('900.00'))
        self.assertEqual(intra['igst'], Decimal('0.00'))

        inter = split_gst_components(Decimal('1800.00'), 'Maharashtra', 'Karnataka')
        self.assertEqual(inter['igst'], Decimal('1800.00'))
        self.assertEqual(inter['cgst'], Decimal('0.00'))

    def test_public_quote_response_serializer(self):
        self.assertTrue(PublicQuoteResponseSerializer(data={'action': 'accept'}).is_valid())
        self.assertFalse(PublicQuoteResponseSerializer(data={'action': 'invalid'}).is_valid())

    def test_quote_routes_resolve(self):
        uid = '11111111-1111-1111-1111-111111111111'
        self.assertEqual(resolve('/api/crm/quotes/').url_name, 'crm-quotes-list')
        self.assertEqual(resolve(f'/api/crm/quotes/{uid}/pdf/').url_name, 'crm-quotes-pdf')
        self.assertEqual(resolve('/api/crm/public/quotes/tok123/').url_name, 'crm-public-quote-detail')
        self.assertEqual(resolve('/api/crm/public/quotes/tok123/respond/').url_name, 'crm-public-quote-respond')
