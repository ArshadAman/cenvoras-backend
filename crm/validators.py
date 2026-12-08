from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from rest_framework.exceptions import ValidationError

from crm.cache import get_cached_custom_fields

_url_validator = URLValidator()


def _allowed_option_values(options: list[Any]) -> set[str]:
    values: set[str] = set()
    for opt in options or []:
        if isinstance(opt, dict) and 'value' in opt:
            values.add(str(opt['value']))
        elif isinstance(opt, str):
            values.add(opt)
    return values


def _coerce_value(field_type: str, value: Any, options: list[Any]) -> Any:
    if field_type in ('text', 'phone'):
        return str(value).strip()
    if field_type in ('number', 'currency'):
        try:
            return float(Decimal(str(value)))
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError('Must be a valid number.')
    if field_type == 'checkbox':
        if isinstance(value, bool):
            return value
        if str(value).lower() in ('true', '1', 'yes'):
            return True
        if str(value).lower() in ('false', '0', 'no'):
            return False
        raise ValueError('Must be true or false.')
    if field_type == 'date':
        if isinstance(value, date) and not isinstance(value, datetime):
            return value.isoformat()
        try:
            return date.fromisoformat(str(value)[:10]).isoformat()
        except ValueError:
            raise ValueError('Must be an ISO date (YYYY-MM-DD).')
    if field_type == 'datetime':
        if isinstance(value, datetime):
            return value.isoformat()
        try:
            return datetime.fromisoformat(str(value).replace('Z', '+00:00')).isoformat()
        except ValueError:
            raise ValueError('Must be an ISO datetime.')
    if field_type == 'url':
        try:
            _url_validator(str(value))
            return str(value)
        except DjangoValidationError:
            raise ValueError('Must be a valid URL.')
    if field_type == 'select':
        allowed = _allowed_option_values(options)
        s_val = str(value)
        if allowed and s_val not in allowed:
            raise ValueError(f'Invalid option "{s_val}".')
        return s_val
    if field_type == 'multiselect':
        if not isinstance(value, list):
            raise ValueError('Must be a list of values.')
        allowed = _allowed_option_values(options)
        cleaned = [str(v) for v in value]
        if allowed:
            invalid = [v for v in cleaned if v not in allowed]
            if invalid:
                raise ValueError(f'Invalid options: {", ".join(invalid)}.')
        return cleaned
    return value


def validate_custom_data(
    tenant_id: Any,
    entity_type: str,
    custom_data: dict[str, Any] | None,
    *,
    enforce_required: bool = True,
) -> dict[str, Any]:
    """Validate and normalize JSONB custom_data against cached tenant CustomFieldDefinitions."""
    if custom_data is None:
        custom_data = {}
    if not isinstance(custom_data, dict):
        raise ValidationError({'custom_data': 'Must be a JSON object.'})

    definitions = get_cached_custom_fields(tenant_id, entity_type)
    if not definitions:
        return custom_data

    def_by_key = {d['key']: d for d in definitions}
    errors: dict[str, str] = {}
    cleaned: dict[str, Any] = {}

    for key, defn in def_by_key.items():
        val = custom_data.get(key)
        is_empty = val is None or val == '' or val == []
        if is_empty:
            if enforce_required and defn['is_required']:
                errors[key] = f"{defn['label']} is required."
            continue
        try:
            cleaned[key] = _coerce_value(defn['field_type'], val, defn['options'])
        except ValueError as exc:
            errors[key] = str(exc)

    # Preserve extra unmapped keys if already present without crashing
    for key, val in custom_data.items():
        if key not in def_by_key and key not in cleaned:
            cleaned[key] = val

    if errors:
        raise ValidationError({'custom_data': errors})
    return cleaned
