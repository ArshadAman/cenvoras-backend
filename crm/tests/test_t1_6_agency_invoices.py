from django.test import SimpleTestCase
from django.urls import resolve

from crm.serializers_billing import (
    ConvertQuoteToInvoiceSerializer,
    RecordAgencyPaymentSerializer,
)


class AgencyInvoiceTests(SimpleTestCase):
    def test_convert_quote_to_invoice_serializer_percentage_bounds(self):
        self.assertTrue(
            ConvertQuoteToInvoiceSerializer(
                data={'invoice_type': 'milestone_advance', 'percentage': '30.00', 'milestone_label': '30% Token'}
            ).is_valid()
        )
        self.assertFalse(ConvertQuoteToInvoiceSerializer(data={'percentage': '0'}).is_valid())
        self.assertFalse(ConvertQuoteToInvoiceSerializer(data={'percentage': '120'}).is_valid())

    def test_record_payment_serializer_requires_positive_amount(self):
        self.assertTrue(RecordAgencyPaymentSerializer(data={'amount': '5000.00', 'method': 'upi'}).is_valid())
        self.assertFalse(RecordAgencyPaymentSerializer(data={'amount': '0'}).is_valid())

    def test_invoice_routes_resolve(self):
        uid = '11111111-1111-1111-1111-111111111111'
        self.assertEqual(resolve(f'/api/crm/quotes/{uid}/convert-to-invoice/').url_name, 'crm-quotes-convert-to-invoice')
        self.assertEqual(resolve('/api/crm/invoices/').url_name, 'crm-invoices-list')
        self.assertEqual(resolve(f'/api/crm/invoices/{uid}/pdf/').url_name, 'crm-invoices-pdf')
        self.assertEqual(resolve(f'/api/crm/invoices/{uid}/record-payment/').url_name, 'crm-invoices-record-payment')
