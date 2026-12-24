from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from crm.models_billing import AgencyInvoice, AgencyPayment, AgencyQuote
from crm.models_core import Account, Contact, Deal, Pipeline, PipelineStage
from crm.models_portal import (
    ClientApproval,
    ClientPortalOTP,
    ClientPortalSettings,
    DealExpense,
    PromoCode,
    ProposalSignature,
    QuotePaymentSchedule,
    hash_secret,
)

User = get_user_model()


class Layer1PortalTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.tenant = User.objects.create_user(
            username='crm_l1_owner',
            email='owner@l1.test',
            password='TestPassword123!',
            role='admin',
        )
        self.other_tenant = User.objects.create_user(
            username='crm_l1_other',
            email='other@l1.test',
            password='TestPassword123!',
            role='admin',
        )
        self.portal = ClientPortalSettings.objects.create(
            tenant=self.tenant,
            slug='acme-studio',
            brand_name='Acme Studio',
            payment_provider='upi_qr',
            upi_vpa='acme@upi',
            upi_payee_name='Acme Studio',
            enable_tips=True,
        )
        self.account = Account.objects.create(tenant=self.tenant, name='Client Corp')
        self.contact = Contact.objects.create(
            tenant=self.tenant,
            account=self.account,
            first_name='Riya',
            last_name='Shah',
            email='riya@client.test',
        )
        self.other_contact = Contact.objects.create(
            tenant=self.tenant,
            first_name='Stranger',
            email='stranger@client.test',
        )
        self.pipeline = Pipeline.objects.create(tenant=self.tenant, name='Sales')
        self.stage = PipelineStage.objects.create(
            pipeline=self.pipeline,
            name='Proposal',
            order=0,
            win_probability=50,
        )
        self.deal = Deal.objects.create(
            tenant=self.tenant,
            title='Website Redesign',
            pipeline=self.pipeline,
            stage=self.stage,
            account=self.account,
            primary_contact=self.contact,
            value=Decimal('100000.00'),
        )
        self.quote = AgencyQuote.objects.create(
            tenant=self.tenant,
            quote_number='QT-L1-0001',
            deal=self.deal,
            account=self.account,
            contact=self.contact,
            title='Redesign Proposal',
            status='sent',
            subtotal=Decimal('50000.00'),
            tax_total=Decimal('9000.00'),
            total_amount=Decimal('59000.00'),
            requires_signature=True,
            packages_json=[
                {'id': 'pkg_std', 'kind': 'package', 'name': 'Standard', 'price': '50000', 'gst_rate': '18'},
                {'id': 'pkg_pro', 'kind': 'package', 'name': 'Pro', 'price': '80000', 'gst_rate': '18'},
                {'id': 'add_seo', 'kind': 'addon', 'name': 'SEO Pack', 'price': '10000', 'gst_rate': '18'},
            ],
        )
        QuotePaymentSchedule.objects.create(
            quote=self.quote,
            order=0,
            label='Booking Deposit (50%)',
            percent=Decimal('50.00'),
            due_rule='on_signature',
        )

    def test_routes_resolve(self):
        self.assertEqual(resolve('/api/crm/portal/acme-studio/request-otp/').url_name, 'crm-portal-request-otp')
        self.assertEqual(resolve('/api/crm/portal/acme-studio/verify-otp/').url_name, 'crm-portal-verify-otp')
        self.assertEqual(resolve('/api/crm/portal/acme-studio/summary/').url_name, 'crm-portal-summary')
        self.assertEqual(resolve('/api/crm/public/quotes/tok/preview-total/').url_name, 'crm-public-quote-preview-total')
        self.assertEqual(resolve('/api/crm/public/quotes/tok/sign/').url_name, 'crm-public-quote-sign')
        self.assertEqual(resolve('/api/crm/analytics/deal-profit/').url_name, 'crm-analytics-deal-profit')

    def test_otp_verify_summary_and_isolation(self):
        # Seed known OTP hash directly
        ClientPortalOTP.objects.create(
            tenant=self.tenant,
            contact=self.contact,
            channel='email',
            destination='riya@client.test',
            code_hash=hash_secret('123456'),
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        # Wrong code increments attempts
        bad = self.client.post(
            '/api/crm/portal/acme-studio/verify-otp/',
            {'destination': 'riya@client.test', 'code': '000000'},
            format='json',
        )
        self.assertEqual(bad.status_code, 401)
        self.assertEqual(ClientPortalOTP.objects.first().attempts, 1)

        # Correct code issues opaque portal token
        ok = self.client.post(
            '/api/crm/portal/acme-studio/verify-otp/',
            {'destination': 'riya@client.test', 'code': '123456'},
            format='json',
        )
        self.assertEqual(ok.status_code, 200)
        token = ok.data['portal_token']

        # Summary requires valid token
        self.assertEqual(self.client.get('/api/crm/portal/acme-studio/summary/').status_code, 401)
        summ = self.client.get(
            '/api/crm/portal/acme-studio/summary/',
            HTTP_X_PORTAL_TOKEN=token,
        )
        self.assertEqual(summ.status_code, 200)
        self.assertEqual(len(summ.data['proposals']), 1)

        # Approval belonging to stranger deal cannot be decided by Riya
        other_deal = Deal.objects.create(
            tenant=self.tenant,
            title='Other Deal',
            pipeline=self.pipeline,
            stage=self.stage,
            primary_contact=self.other_contact,
        )
        other_appr = ClientApproval.objects.create(
            tenant=self.tenant,
            deal=other_deal,
            contact=self.other_contact,
            title='Secret Mockup',
        )
        deny = self.client.post(
            f'/api/crm/portal/acme-studio/approvals/{other_appr.id}/decide/',
            {'status': 'approved'},
            format='json',
            HTTP_X_PORTAL_TOKEN=token,
        )
        self.assertEqual(deny.status_code, 404)

    def test_interactive_preview_and_atomic_sign_spawns_deposit_invoice(self):
        prev = self.client.post(
            f'/api/crm/public/quotes/{self.quote.public_token}/preview-total/',
            {'selected_package_id': 'pkg_pro', 'selected_addon_ids': ['add_seo']},
            format='json',
        )
        self.assertEqual(prev.status_code, 200)
        # 80,000 + 10,000 = 90,000; 18% GST = 16,200; Total = 106,200
        self.assertEqual(prev.data['subtotal'], '90000.00')
        self.assertEqual(prev.data['tax_total'], '16200.00')
        self.assertEqual(prev.data['total_amount'], '106200.00')

        sign_resp = self.client.post(
            f'/api/crm/public/quotes/{self.quote.public_token}/sign/',
            {
                'signer_name': 'Riya Shah',
                'signer_email': 'riya@client.test',
                'signature_type': 'typed',
                'signature_data': 'Riya Shah',
                'consent_accepted': True,
                'selected_package_id': 'pkg_pro',
                'selected_addon_ids': ['add_seo'],
            },
            format='json',
        )
        self.assertEqual(sign_resp.status_code, 201)
        self.assertEqual(ProposalSignature.objects.filter(quote=self.quote).count(), 1)
        self.assertEqual(sign_resp.data['deposit_invoice']['total_amount'], '53100.00')

        # Double-signing is blocked with 409
        dup = self.client.post(
            f'/api/crm/public/quotes/{self.quote.public_token}/sign/',
            {
                'signer_name': 'Riya Shah',
                'signer_email': 'riya@client.test',
                'signature_type': 'typed',
                'signature_data': 'Riya Shah',
                'consent_accepted': True,
            },
            format='json',
        )
        self.assertEqual(dup.status_code, 409)

    def test_promo_checkout_and_idempotent_webhook(self):
        inv = AgencyInvoice.objects.create(
            tenant=self.tenant,
            invoice_number='INV-L1-0001',
            deal=self.deal,
            subtotal=Decimal('10000.00'),
            tax_total=Decimal('1800.00'),
            total_amount=Decimal('11800.00'),
            balance_due=Decimal('11800.00'),
            status='sent',
        )
        PromoCode.objects.create(
            tenant=self.tenant,
            code='SAVE10',
            discount_type='percent',
            value=Decimal('10.00'),
            is_active=True,
        )
        pr = self.client.post(
            f'/api/crm/public/invoices/{inv.id}/apply-promo/',
            {'code': 'save10'},
            format='json',
        )
        self.assertEqual(pr.status_code, 200)
        self.assertEqual(pr.data['promo_discount_amount'], '1180.00')
        self.assertEqual(pr.data['total_amount'], '10620.00')

        co = self.client.post(
            f'/api/crm/public/invoices/{inv.id}/checkout/',
            {'tip_amount': '380.00'},
            format='json',
        )
        self.assertEqual(co.status_code, 200)
        self.assertEqual(co.data['amount_due'], '11000.00')
        self.assertIn('upi://pay?pa=acme%40upi', co.data['upi_qr_payload'])

        order_id = co.data['order_id']
        wh1 = self.client.post(
            '/api/crm/webhooks/payments/cashfree/acme-studio/',
            {'order_id': order_id, 'reference_number': 'TXN-999', 'amount': '11000.00'},
            format='json',
        )
        self.assertEqual(wh1.status_code, 200)
        self.assertEqual(wh1.data['status'], 'recorded')
        self.assertEqual(wh1.data['invoice_status'], 'paid')

        # Duplicate webhook must NOT double-record payment
        wh2 = self.client.post(
            '/api/crm/webhooks/payments/cashfree/acme-studio/',
            {'order_id': order_id, 'reference_number': 'TXN-999', 'amount': '11000.00'},
            format='json',
        )
        self.assertEqual(wh2.status_code, 200)
        self.assertEqual(wh2.data['status'], 'duplicate_ignored')
        self.assertEqual(AgencyPayment.objects.filter(invoice=inv).count(), 1)

    @patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True})
    def test_deal_profit_report_json_and_csv(self, _mock_ent):
        AgencyInvoice.objects.create(
            tenant=self.tenant,
            invoice_number='INV-L1-0002',
            deal=self.deal,
            subtotal=Decimal('40000.00'),
            tax_total=Decimal('0.00'),
            total_amount=Decimal('40000.00'),
            amount_paid=Decimal('40000.00'),
            balance_due=Decimal('0.00'),
            status='paid',
        )
        DealExpense.objects.create(
            tenant=self.tenant,
            deal=self.deal,
            description='Hosting',
            amount=Decimal('10000.00'),
            approval_status='approved',
        )
        DealExpense.objects.create(
            tenant=self.tenant,
            deal=self.deal,
            description='Travel',
            amount=Decimal('5000.00'),
            approval_status='pending',
        )
        self.client.force_authenticate(user=self.tenant)
        resp = self.client.get('/api/crm/analytics/deal-profit/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['totals']['revenue'], '40000.00')
        self.assertEqual(resp.data['totals']['approved_expenses'], '10000.00')
        self.assertEqual(resp.data['totals']['pending_expenses'], '5000.00')
        self.assertEqual(resp.data['totals']['net_profit'], '30000.00')

        csv_resp = self.client.get('/api/crm/analytics/deal-profit/?export=csv')
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn('TOTAL,,40000.00,10000.00,5000.00,30000.00', csv_resp.content.decode('utf-8'))
