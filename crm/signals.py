from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from crm.cache import (
    invalidate_custom_fields_cache,
    invalidate_dashboard_cache,
    invalidate_pipelines_cache,
    invalidate_webform_cache,
)
from crm.models import CustomFieldDefinition, Deal, Pipeline, PipelineStage, WebForm


@receiver([post_save, post_delete], sender=Pipeline)
def _on_pipeline_changed(sender, instance, **kwargs):
    invalidate_pipelines_cache(instance.tenant_id)


@receiver([post_save, post_delete], sender=PipelineStage)
def _on_stage_changed(sender, instance, **kwargs):
    if instance.pipeline_id:
        invalidate_pipelines_cache(instance.pipeline.tenant_id)


@receiver([post_save, post_delete], sender=CustomFieldDefinition)
def _on_custom_field_changed(sender, instance, **kwargs):
    invalidate_custom_fields_cache(instance.tenant_id, instance.entity_type)


@receiver([post_save, post_delete], sender=Deal)
def _on_deal_changed(sender, instance, **kwargs):
    invalidate_dashboard_cache(instance.tenant_id)


@receiver([post_save, post_delete], sender=WebForm)
def _on_webform_changed(sender, instance, **kwargs):
    invalidate_webform_cache(instance.slug)
