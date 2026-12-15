from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from billing.models import Customer, SalesInvoice
from billing.models_sidecar import EWayBill
from integration.perione.client import PeriOneAPIError
from integration.perione.resilience import CircuitBreakerOpenError, ServiceCircuitBreaker
from integration.perione.validators import PreFlightValidationError, validate_eway_payload

User = get_user_model()

MOCK_SETTINGS = dict(
    PERIONE_MODE='sandbox',
    PERIONE_BASE_URL='https://staging.perione.in',
    PERIONE_EMAIL='test@cenvora.app',
    PERIONE_EWAY_CLIENT_ID='PEWAYS_TEST',
    PERIONE_EWAY_CLIENT_SECRET='PEWAYS_SECRET',
    PERIONE_EINV_CLIENT_ID='PEINVS_TEST',
    PERIONE_EINV_CLIENT_SECRET='PEINVS_SECRET',
    PERIONE_DEFAULT_USERNAME='Bluefox',
    PERIONE_DEFAULT_PASSWORD='BluefoxPassword',
    PERIONE_DEFAULT_GSTIN='29AARFB4347G000',
    PERIONE_CB_FAILURE_THRESHOLD=3,
    PERIONE_CB_RECOVERY_SECONDS=30,
)


def _mock_response(json_data, status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    resp.text = str(json_data)
    return resp


@override_settings(**MOCK_SETTINGS)
class PeriOneProductionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username='perione_prod_tester',
            email='tester@example.com',
            password='TestPassword123!',
            gstin='29AARFB4347G000',
            business_name='Test Corp',
            business_address='MG Road',
            pincode='560001',
        )
        self.customer = Customer.objects.create(
            name='Buyer Corp',
            gstin='29AARFB4347G000',
            address='Residency Road',
            pincode='560002',
            created_by=self.user,
        )
        self.invoice = SalesInvoice.objects.create(
            invoice_number='INV-TEST-001',
            invoice_date=date(2026, 12, 1),
            customer=self.customer,
            customer_name='Buyer Corp',
            place_of_supply='29',
            total_amount=Decimal('60000.00'),
            created_by=self.user,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    @override_settings(PERIONE_EWAY_CLIENT_ID='', PERIONE_EWAY_CLIENT_SECRET='')
    def test_missing_env_fails_loudly_with_503(self):
        resp = self.client.get('/api/integration/compliance/lookup/gstin/?gstin=29AARFB4347G000')
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.data['errors'][0]['code'], 'PERIONE_NOT_CONFIGURED')

    def test_preflight_validator_rejects_missing_pincode_and_hsn(self):
        with self.assertRaises(PreFlightValidationError) as ctx:
            validate_eway_payload({
                'fromGstin': '29AARFB4347G000',
                'toGstin': 'URP',
                'fromPincode': '',
                'toPincode': '5600',
                'fromStateCode': 29,
                'toStateCode': 29,
                'transMode': '1',
                'transDistance': 50,
                'vehicleNo': 'KA01AB1234',
                'itemList': [{'hsnCode': '12'}],
            })
        fields = {e['field'] for e in ctx.exception.errors}
        self.assertIn('from_pincode', fields)
        self.assertIn('to_pincode', fields)
        self.assertIn('items[0].hsn_code', fields)

    def test_config_etag_304(self):
        r1 = self.client.get('/api/integration/compliance/config/')
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1['Cache-Control'], 'no-store')
        etag = r1['ETag']
        r2 = self.client.get('/api/integration/compliance/config/', HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(r2.status_code, 304)

    def test_circuit_breaker_opens_after_threshold(self):
        cb = ServiceCircuitBreaker('eway')
        for _ in range(3):
            cb.record_failure()
        with self.assertRaises(CircuitBreakerOpenError):
            cb.before_call()
        cb.record_success()
        cb.before_call()  # should not raise

    def test_partial_unique_constraint_prevents_duplicate_active_ewb(self):
        EWayBill.objects.create(invoice=self.invoice, status='draft', created_by=self.user)
        with self.assertRaises(IntegrityError):
            EWayBill.objects.create(invoice=self.invoice, status='draft', created_by=self.user)

    @patch('integration.perione.client.requests.request')
    def test_two_phase_draft_generate_part_b_cancel_and_pagination(self, mock_req):
        # Save draft transport details
        draft = self.client.put(
            '/api/integration/compliance/eway-bills/draft/',
            {
                'invoice_id': str(self.invoice.id),
                'from_pincode': '560001',
                'to_pincode': '560002',
                'vehicle_no': 'KA01AB1234',
                'distance_km': 120,
            },
            format='json',
        )
        self.assertEqual(draft.status_code, 200)
        self.assertEqual(draft.data['status'], 'draft')

        # Generate EWB with mocked real PeriOne response
        mock_req.return_value = _mock_response({
            'status_cd': '1',
            'ewayBillNo': '123456789012',
            'ewayBillDate': '15/12/2026 06:00:00 PM',
            'validUpto': '16/12/2026 11:59:00 PM',
        })
        from inventory.models import Product
        from billing.models import SalesInvoiceItem
        prod = Product.objects.create(name='Widget', hsn_sac_code='8544', price=100, tax=18, created_by=self.user)
        SalesInvoiceItem.objects.create(sales_invoice=self.invoice, product=prod, quantity=1, price=60000, amount=60000, tax=9152.54, hsn_sac_code='8544')

        gen = self.client.post(
            '/api/integration/compliance/eway-bills/generate/',
            {
                'invoice_id': str(self.invoice.id),
                'from_pincode': '560001',
                'to_pincode': '560002',
                'vehicle_no': 'KA01AB1234',
                'distance_km': 120,
            },
            format='json',
        )
        self.assertEqual(gen.status_code, 201)
        self.assertEqual(gen.data['eway_bill_number'], '123456789012')
        self.assertEqual(gen['X-Idempotent-Replay'], 'false')

        # Second call replays existing generated EWB (no second HTTP call)
        replay = self.client.post(
            '/api/integration/compliance/eway-bills/generate/',
            {
                'invoice_id': str(self.invoice.id),
                'from_pincode': '560001',
                'to_pincode': '560002',
                'vehicle_no': 'KA01AB1234',
                'distance_km': 120,
            },
            format='json',
        )
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay['X-Idempotent-Replay'], 'true')
        self.assertEqual(mock_req.call_count, 1)

        # Stale version Part-B update -> 409 Conflict
        stale = self.client.post(
            f'/api/integration/compliance/eway-bills/{gen.data["id"]}/part-b/',
            {'vehicle_no': 'KA05XY9999', 'version': 1},
            format='json',
        )
        self.assertEqual(stale.status_code, 409)

        # Cursor-paginated list (zero N+1)
        with self.assertNumQueries(1):
            lst = self.client.get('/api/integration/compliance/eway-bills/?limit=10')
        self.assertEqual(lst.status_code, 200)
        self.assertEqual(len(lst.data['results']), 1)

        # Watermarked PDF slip
        pdf = self.client.get(f'/api/integration/compliance/eway-bills/{gen.data["id"]}/pdf/')
        self.assertEqual(pdf.status_code, 200)
        self.assertIn(b'SANDBOX / NOT FOR TRANSIT', pdf.content)

        # Cancel EWB
        mock_req.return_value = _mock_response({'status_cd': '1', 'ewayBillNo': '123456789012'})
        cancel = self.client.post(
            f'/api/integration/compliance/eway-bills/{gen.data["id"]}/cancel/',
            {'remarks': 'Test cancel', 'version': gen.data['version']},
            format='json',
        )
        self.assertEqual(cancel.status_code, 200)
        self.assertEqual(cancel.data['status'], 'cancelled')
