from django.test import SimpleTestCase

from cenvoras.celery import app as celery_app
from crm.tasks import (
    dispatch_task_reminders,
    flag_rotten_deals,
    send_onboarding_drip_emails,
)


class CeleryBeatScheduleTests(SimpleTestCase):
    def test_crm_beat_schedules_are_registered(self):
        schedule = celery_app.conf.beat_schedule
        self.assertIn('crm-task-15m-reminders', schedule)
        self.assertEqual(schedule['crm-task-15m-reminders']['task'], 'crm.tasks.dispatch_task_reminders')
        self.assertIn('crm-flag-rotten-deals', schedule)
        self.assertEqual(schedule['crm-flag-rotten-deals']['task'], 'crm.tasks.flag_rotten_deals')
        self.assertIn('crm-onboarding-drip', schedule)
        self.assertEqual(schedule['crm-onboarding-drip']['task'], 'crm.tasks.send_onboarding_drip_emails')

    def test_crm_task_queues(self):
        self.assertEqual(dispatch_task_reminders.queue, 'crm_high')
        self.assertEqual(flag_rotten_deals.queue, 'crm_low')
        self.assertEqual(send_onboarding_drip_emails.queue, 'crm_low')
