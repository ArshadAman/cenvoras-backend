from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import PerpetualLicense, TenantSubscription
from .services import invalidate_subscription_cache


@receiver(post_save, sender=TenantSubscription)
@receiver(post_delete, sender=TenantSubscription)
@receiver(post_save, sender=PerpetualLicense)
@receiver(post_delete, sender=PerpetualLicense)
def clear_subscription_gate_cache(sender, instance, **kwargs):
    tenant = getattr(instance, 'tenant', None)
    if tenant is not None:
        invalidate_subscription_cache(tenant)
