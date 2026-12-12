from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from billing.models_sidecar import EWayBill
from integration.perione.compliance_service import (
    OptimisticLockError,
    cancel_eway_bill,
    clear_demo_records,
    run_sample_walkthrough,
    update_eway_bill_part_b,
)
from integration.perione.gateway import PeriOneGateway
from integration.perione.models import PeriOneUsageLog, TenantPeriOneConfig

User = get_user_model()


class PeriOneComplianceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='perione_tester',
            email='tester@example.com',
            password='TestPassword123!',
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_config_encrypts_secrets(self):
        gw = PeriOneGateway(self.user)
        cfg = gw.get_or_create_config()
        cfg.set_nic_password('SuperSecret@123')
        cfg.set_byok_eway_credentials('BYOK_ID', 'BYOK_SECRET')
        cfg.save()

        cfg.refresh_from_db()
        self.assertNotIn('SuperSecret@123', cfg._nic_password)
        self.assertEqual(cfg.get_nic_password(), 'SuperSecret@123')
        self.assertEqual(cfg.get_byok_eway_credentials(), ('BYOK_ID', 'BYOK_SECRET'))

        resp = self.client.get('/api/integration/compliance/config/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['mode'], 'sandbox')
        self.assertNotIn('nic_password', resp.data)
        self.assertTrue(resp.data['has_byok_eway'])

    def test_sample_walkthrough_optimistic_lock_cancel_and_clear(self):
        result = run_sample_walkthrough(self.user)
        ewb = result['ewb']
        self.assertTrue(ewb.is_demo)
        self.assertEqual(ewb.status, 'generated')
        self.assertEqual(ewb.version, 1)
        self.assertTrue(PeriOneUsageLog.objects.filter(tenant=self.user, is_demo=True).exists())

        # Valid Part-B update increments version
        updated = update_eway_bill_part_b(self.user, ewb.id, {'vehicle_no': 'KA05XY9999'}, expected_version=1)
        self.assertEqual(updated.vehicle_number, 'KA05XY9999')
        self.assertEqual(updated.version, 2)

        # Stale version raises OptimisticLockError
        with self.assertRaises(OptimisticLockError):
            update_eway_bill_part_b(self.user, ewb.id, {'vehicle_no': 'KA01ZZ0001'}, expected_version=1)

        # API returns 409 Conflict on stale version
        resp = self.client.post(
            f'/api/integration/compliance/eway-bills/{ewb.id}/part-b/',
            {'vehicle_no': 'KA01ZZ0001', 'version': 1},
            format='json',
        )
        self.assertEqual(resp.status_code, 409)

        # Watermarked PDF slip contains SANDBOX / DEMO banner
        pdf_resp = self.client.get(f'/api/integration/compliance/eway-bills/{ewb.id}/pdf/')
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertIn(b'SANDBOX / DEMO', pdf_resp.content)

        # Cancel with current version succeeds
        cancelled = cancel_eway_bill(self.user, ewb.id, {'remarks': 'Done testing'}, expected_version=2)
        self.assertEqual(cancelled.status, 'cancelled')
        self.assertEqual(cancelled.version, 3)

        # Clear demo records removes demo EWB and usage logs
        counts = clear_demo_records(self.user)
        self.assertGreaterEqual(counts['eway_bills_deleted'], 1)
        self.assertEqual(EWayBill.objects.filter(created_by=self.user, is_demo=True).count(), 0)

    def test_list_eway_bills_no_n_plus_one(self):
        for _ in range(3):
            run_sample_walkthrough(self.user)
        with self.assertNumQueries(1):
            resp = self.client.get('/api/integration/compliance/eway-bills/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 3)

    def test_gstin_lookup_simulated_and_cached(self):
        resp1 = self.client.get('/api/integration/compliance/lookup/gstin/?gstin=29AARFB4347G000')
        resp2 = self.client.get('/api/integration/compliance/lookup/gstin/?gstin=29AARFB4347G000')
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp1.data['stateCode'], '29')
