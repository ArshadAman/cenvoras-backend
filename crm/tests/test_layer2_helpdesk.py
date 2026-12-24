from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from crm.models_helpdesk import ChannelAccount, Conversation, KBArticle, Message, SLAPolicy, Ticket
from crm.models_portal import ClientPortalSettings

User = get_user_model()


class Layer2HelpdeskTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.tenant = User.objects.create_user(
            username='crm_l2_owner',
            email='owner@l2.test',
            password='TestPassword123!',
            role='admin',
        )
        self.other_tenant = User.objects.create_user(
            username='crm_l2_other',
            email='other@l2.test',
            password='TestPassword123!',
            role='admin',
        )
        self.portal = ClientPortalSettings.objects.create(
            tenant=self.tenant,
            slug='l2-studio',
            brand_name='L2 Studio',
        )

    def test_idempotent_inbox_webhook_ingestion(self):
        payload = {
            'external_thread_id': 'wa_thread_1',
            'external_message_id': 'wamid_123',
            'sender_phone': '+919876543210',
            'sender_name': 'Aarav Patel',
            'body': 'Need pricing for website redesign',
        }
        r1 = self.client.post('/api/crm/webhooks/inbox/whatsapp/l2-studio/', payload, format='json')
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r1.data['status'], 'ingested')

        r2 = self.client.post('/api/crm/webhooks/inbox/whatsapp/l2-studio/', payload, format='json')
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.data['status'], 'duplicate_ignored')
        self.assertEqual(Conversation.objects.filter(tenant=self.tenant).count(), 1)
        self.assertEqual(Message.objects.filter(tenant=self.tenant).count(), 1)

    def test_public_live_chat_and_kb_visibility(self):
        ch = ChannelAccount.objects.create(
            tenant=self.tenant,
            channel='live_chat',
            name='Main Website Widget',
        )
        chat_resp = self.client.post(
            f'/api/crm/public/chat/{ch.widget_key}/message/',
            {'name': 'Maya', 'email': 'maya@example.com', 'body': 'Hi, are you available?'},
            format='json',
        )
        self.assertEqual(chat_resp.status_code, 201)

        KBArticle.objects.create(
            tenant=self.tenant,
            title='Public Guide',
            slug='public-guide',
            body='Visible to clients',
            is_public=True,
        )
        KBArticle.objects.create(
            tenant=self.tenant,
            title='Internal Runbook',
            slug='internal-runbook',
            body='Staff only',
            is_public=False,
        )
        kb_resp = self.client.get('/api/crm/public/kb/l2-studio/')
        self.assertEqual(kb_resp.status_code, 200)
        titles = [a['title'] for a in kb_resp.data]
        self.assertEqual(titles, ['Public Guide'])

    @patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True})
    def test_ticket_sla_reply_and_tenant_isolation(self, _mock_ent):
        SLAPolicy.objects.create(
            tenant=self.tenant,
            name='Urgent SLA',
            priority='urgent',
            first_response_minutes=15,
            resolution_minutes=120,
        )
        conv = Conversation.objects.create(
            tenant=self.tenant,
            channel='email',
            subject='Invoice issue',
        )
        self.client.force_authenticate(user=self.tenant)
        t_resp = self.client.post(
            '/api/crm/helpdesk/tickets/',
            {'subject': 'Cannot download invoice', 'priority': 'urgent', 'conversation': str(conv.id)},
            format='json',
        )
        self.assertEqual(t_resp.status_code, 201)
        ticket_id = t_resp.data['id']
        self.assertIsNotNone(t_resp.data['first_response_due_at'])
        self.assertIsNotNone(t_resp.data['resolution_due_at'])

        # Replying to linked conversation records first_responded_at
        rep = self.client.post(
            f'/api/crm/inbox/conversations/{conv.id}/reply/',
            {'body': 'We have re-sent your PDF link!'},
            format='json',
        )
        self.assertEqual(rep.status_code, 201)
        ticket = Ticket.objects.get(id=ticket_id)
        self.assertIsNotNone(ticket.first_responded_at)

        # Other tenant cannot see or access this ticket
        self.client.force_authenticate(user=self.other_tenant)
        self.assertEqual(self.client.get(f'/api/crm/helpdesk/tickets/{ticket_id}/').status_code, 404)

    @patch('crm.permissions.get_tenant_entitlements', return_value={'has_crm': True})
    def test_ticket_comments_internal_privacy_and_portal_submission(self, _mock_ent):
        from datetime import timedelta
        from django.utils import timezone
        from crm.models_core import Contact
        from crm.models_portal import ClientPortalSession, hash_secret

        contact = Contact.objects.create(tenant=self.tenant, first_name='Sara', email='sara@client.test')
        ClientPortalSession.objects.create(
            tenant=self.tenant,
            contact=contact,
            token_hash=hash_secret('tok_sara'),
            expires_at=timezone.now() + timedelta(days=1),
        )

        # Client submits ticket from portal
        self.client.force_authenticate(user=None)
        ct = self.client.post(
            '/api/crm/portal/l2-studio/tickets/',
            {'subject': 'Need logo resize', 'description': 'SVG please', 'priority': 'high'},
            format='json',
            HTTP_X_PORTAL_TOKEN='tok_sara',
        )
        self.assertEqual(ct.status_code, 201)
        tid = ct.data['id']

        # Staff adds internal note + public reply
        self.client.force_authenticate(user=self.tenant)
        self.client.post(
            f'/api/crm/helpdesk/tickets/{tid}/comments/',
            {'body': 'SECRET INTERNAL NOTE', 'is_internal': True},
            format='json',
        )
        self.client.post(
            f'/api/crm/helpdesk/tickets/{tid}/comments/',
            {'body': 'Working on it!', 'is_internal': False},
            format='json',
        )
        self.assertIsNotNone(Ticket.objects.get(id=tid).first_responded_at)

        # Portal summary exposes public reply ONLY (never internal note)
        self.client.force_authenticate(user=None)
        summ = self.client.get('/api/crm/portal/l2-studio/summary/', HTTP_X_PORTAL_TOKEN='tok_sara')
        self.assertEqual(summ.status_code, 200)
        bodies = [c['body'] for c in summ.data['tickets'][0]['comments']]
        self.assertEqual(bodies, ['Working on it!'])

        # Client replies to own ticket
        rep = self.client.post(
            f'/api/crm/portal/l2-studio/tickets/{tid}/reply/',
            {'body': 'Thanks!'},
            format='json',
            HTTP_X_PORTAL_TOKEN='tok_sara',
        )
        self.assertEqual(rep.status_code, 201)
