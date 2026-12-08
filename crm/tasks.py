import logging

from celery import shared_task
from django.utils import timezone
from requests.exceptions import RequestException

logger = logging.getLogger(__name__)


@shared_task(
    bind=True,
    queue='crm_high',
    autoretry_for=(RequestException, TimeoutError),
    retry_backoff=True,
    max_retries=5,
)
def send_crm_whatsapp_task(
    self,
    tenant_id: str,
    activity_id: str,
    recipient_phone: str,
    message_body: str,
):
    """
    Dispatch a WhatsApp Business API message using the tenant's integration config
    and record the delivery metadata on the corresponding ActivityLog.
    """
    from crm.models import ActivityLog

    # Placeholder for tenant-configured WhatsApp Business API client in integration/
    logger.info(
        'CRM WhatsApp API dispatch queued tenant=%s activity=%s phone=%s',
        tenant_id,
        activity_id,
        recipient_phone,
    )
    ActivityLog.objects.filter(id=activity_id, tenant_id=tenant_id).update(
        metadata={
            'delivery_mode': 'whatsapp_api',
            'status': 'queued',
            'processed_at': timezone.now().isoformat(),
        }
    )
    return {'status': 'queued', 'activity_id': activity_id}
