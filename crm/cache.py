from __future__ import annotations

from typing import Any, Callable

from cenvoras.cache_utils import (
    cache_delete_many,
    cache_get_or_set,
    global_cache_key,
    tenant_cache_key,
)

TTL_PIPELINES = 900       # 15 minutes
TTL_CUSTOM_FIELDS = 1800  # 30 minutes
TTL_DASHBOARD = 300       # 5 minutes
TTL_WEBFORM = 600         # 10 minutes


def pipelines_cache_key(tenant_id: Any) -> str:
    return tenant_cache_key('crm', tenant_id, 'pipelines')


def custom_fields_cache_key(tenant_id: Any, entity_type: str) -> str:
    return tenant_cache_key('crm', tenant_id, 'cf', entity_type)


def dashboard_cache_key(tenant_id: Any, date_range: str = '30d') -> str:
    return tenant_cache_key('crm', tenant_id, 'dash', date_range)


def webform_cache_key(slug: str) -> str:
    return global_cache_key('crm_form', slug)


def get_cached_pipelines(tenant_id: Any) -> list[dict[str, Any]]:
    from crm.models import Pipeline

    def _build():
        qs = (
            Pipeline.objects.filter(tenant_id=tenant_id, is_active=True)
            .prefetch_related('stages')
            .order_by('-is_default', 'name')
        )
        return [
            {
                'id': str(p.id),
                'name': p.name,
                'is_default': p.is_default,
                'stages': [
                    {
                        'id': str(s.id),
                        'name': s.name,
                        'order': s.order,
                        'win_probability': s.win_probability,
                        'is_won': s.is_won,
                        'is_lost': s.is_lost,
                        'rotten_days': s.rotten_days,
                        'color': s.color,
                    }
                    for s in p.stages.all()
                ],
            }
            for p in qs
        ]

    return cache_get_or_set(pipelines_cache_key(tenant_id), TTL_PIPELINES, _build)


def invalidate_pipelines_cache(tenant_id: Any) -> None:
    cache_delete_many(pipelines_cache_key(tenant_id))


def get_cached_custom_fields(tenant_id: Any, entity_type: str) -> list[dict[str, Any]]:
    from crm.models import CustomFieldDefinition

    def _build():
        qs = CustomFieldDefinition.objects.filter(
            tenant_id=tenant_id,
            entity_type=entity_type,
            is_active=True,
        ).order_by('order', 'label')
        return [
            {
                'id': str(cf.id),
                'key': cf.key,
                'label': cf.label,
                'field_type': cf.field_type,
                'options': cf.options or [],
                'is_required': cf.is_required,
                'show_in_list': cf.show_in_list,
                'order': cf.order,
            }
            for cf in qs
        ]

    return cache_get_or_set(
        custom_fields_cache_key(tenant_id, entity_type),
        TTL_CUSTOM_FIELDS,
        _build,
    )


def invalidate_custom_fields_cache(tenant_id: Any, entity_type: str) -> None:
    cache_delete_many(custom_fields_cache_key(tenant_id, entity_type))


def get_cached_dashboard_summary(
    tenant_id: Any,
    date_range: str,
    builder: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    return cache_get_or_set(dashboard_cache_key(tenant_id, date_range), TTL_DASHBOARD, builder)


def invalidate_dashboard_cache(tenant_id: Any) -> None:
    cache_delete_many(
        dashboard_cache_key(tenant_id, '7d'),
        dashboard_cache_key(tenant_id, '30d'),
        dashboard_cache_key(tenant_id, '90d'),
        dashboard_cache_key(tenant_id, 'all'),
    )


def get_cached_webform_schema(slug: str) -> dict[str, Any] | None:
    from crm.models import WebForm

    def _build():
        form = (
            WebForm.objects.filter(slug=slug, is_active=True)
            .only(
                'id',
                'name',
                'slug',
                'fields_config',
                'redirect_url',
                'thank_you_message',
                'show_branding',
                'theme_config',
                'is_active',
            )
            .first()
        )
        if not form:
            return None
        return {
            'id': str(form.id),
            'name': form.name,
            'slug': form.slug,
            'fields_config': form.fields_config or [],
            'redirect_url': form.redirect_url,
            'thank_you_message': form.thank_you_message,
            'show_branding': form.show_branding,
            'theme_config': form.theme_config or {},
        }

    return cache_get_or_set(webform_cache_key(slug), TTL_WEBFORM, _build)


def invalidate_webform_cache(slug: str) -> None:
    cache_delete_many(webform_cache_key(slug))
