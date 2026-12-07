from django.db.models import Q
from rest_framework import serializers


def resolve_serializer_tenant(context):
    if not context:
        return None
    if context.get('tenant') is not None:
        return context['tenant']
    request = context.get('request')
    if request and getattr(getattr(request, 'user', None), 'is_authenticated', False):
        return getattr(request.user, 'active_tenant', request.user)
    return None


class TenantScopedPrimaryKeyRelatedField(serializers.PrimaryKeyRelatedField):
    """
    Scopes relational PK lookups to the request user's active_tenant
    at to_internal_value() time, preventing foreign-tenant FK linking
    and foreign UUID/PII enumeration in validation errors.
    """

    def __init__(self, *args, tenant_field='created_by', **kwargs):
        self.tenant_field = tenant_field
        super().__init__(*args, **kwargs)

    def get_queryset(self):
        qs = super().get_queryset()
        if qs is None:
            return qs
        tenant = resolve_serializer_tenant(self.context)
        if tenant is None:
            if self.context and 'request' in self.context:
                return qs.none()
            return qs
        if self.tenant_field == '__user_tenant__':
            return qs.filter(Q(id=tenant.id) | Q(parent=tenant))
        return qs.filter(**{self.tenant_field: tenant})


class TenantScopedSerializerMixin:
    """
    Automatically scopes relational fields on a ModelSerializer using
    TenantScopedPrimaryKeyRelatedField. Override `tenant_field_map`
    on the serializer to customize the lookup path per field, or
    `default_tenant_field` (default: 'created_by').
    """

    default_tenant_field = 'created_by'
    tenant_field_map = {}

    def build_relational_field(self, field_name, relation_info):
        field_class, field_kwargs = super().build_relational_field(field_name, relation_info)
        if issubclass(field_class, serializers.PrimaryKeyRelatedField) and not issubclass(
            field_class, TenantScopedPrimaryKeyRelatedField
        ):
            tenant_field = self.tenant_field_map.get(field_name, self.default_tenant_field)
            if tenant_field is not None:
                field_class = TenantScopedPrimaryKeyRelatedField
                field_kwargs['tenant_field'] = tenant_field
        return field_class, field_kwargs
