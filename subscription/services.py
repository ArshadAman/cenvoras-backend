from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from datetime import timedelta

from django.db.models import Count, Q
from django.utils import timezone

from cenvoras.cache_utils import (
    CACHE_TTL_SHORT,
    cache_get_or_set,
    cache_delete_many,
    tenant_cache_key,
)

from billing.models import Customer, SalesInvoice
from users.models import User

PLAN_CODE_ALIASES = {
    'starter': 'free',
    'free': 'free',
    'growth': 'pro',
    'pro': 'pro',
    'enterprise': 'business',
    'business': 'business',
}

MODULE_FEATURES = {
    'inventory': 'inventory_core',
    'analytics': 'advanced_analytics',
    'ai_copilot': 'ai_copilot',
    'integrations': 'integrations',
    'dashboard': 'dashboard_analytics',
    'reports': 'advanced_reports',
    'forecast': 'sales_forecast',
    'restock': 'restock_predictions',
    'warehouse': 'multi_warehouse',
    'item_pnl': 'item_wise_pnl',
    'stock_ledger': 'stock_ledger',
    'shortage_management': 'shortage_management',
    'priority_support': 'priority_support',
    'team': 'team_management',
    'hr_basic': 'hr_basic',
    'hr_payroll': 'hr_payroll',
}


def days_for_cycle(cycle: str | None) -> int:
    normalized = str(cycle or 'monthly').strip().lower()
    if normalized == 'yearly':
        return 365
    if normalized == 'half_yearly':
        return 180
    if normalized == 'quarterly':
        return 90
    return 30


def normalize_plan_code(code: str | None) -> str:
    return PLAN_CODE_ALIASES.get((code or 'free').strip().lower(), 'free')


def get_tenant(user: User) -> User:
    return getattr(user, 'active_tenant', user)


def is_vip_user(user: User) -> bool:
    tenant = get_tenant(user)
    return bool(getattr(tenant, 'is_lifetime_free', False))


def get_tenant_entitlements(user: User) -> dict[str, bool]:
    """Return {'has_erp': bool, 'has_crm': bool} for the user's active tenant."""
    if not user or not getattr(user, 'is_authenticated', False):
        return {'has_erp': False, 'has_crm': False}
    if getattr(user, 'is_superuser', False) or is_vip_user(user):
        return {'has_erp': True, 'has_crm': True}

    tenant = get_tenant(user)
    sub = getattr(tenant, 'subscription', None)
    if sub is not None:
        return {
            'has_erp': bool(sub.has_erp or getattr(sub.plan, 'has_erp', False)),
            'has_crm': bool(sub.has_crm or getattr(sub.plan, 'has_crm', False)),
        }
    return {'has_erp': True, 'has_crm': False}


def assign_trial_entitlements(user: User, selected_product: str = 'erp'):
    """Assign 14-day trial entitlements on TenantSubscription for erp, crm, or bundle."""
    from subscription.models import BillingCycle, Plan, SubscriptionStatus, TenantSubscription

    prod = (selected_product or 'erp').strip().lower()
    has_erp = prod in ('erp', 'bundle')
    has_crm = prod in ('crm', 'bundle')

    plan = Plan.objects.filter(is_active=True).order_by('monthly_price').first()
    if not plan:
        plan, _ = Plan.objects.get_or_create(
            code='trial_default',
            defaults={'name': '14-Day Trial', 'has_erp': has_erp, 'has_crm': has_crm},
        )

    tenant = get_tenant(user)
    trial_end = getattr(tenant, 'trial_ends_at', None) or (timezone.now() + timedelta(days=14))
    sub, _ = TenantSubscription.objects.update_or_create(
        tenant=tenant,
        defaults={
            'plan': plan,
            'billing_cycle': BillingCycle.MONTHLY,
            'status': SubscriptionStatus.TRIAL,
            'current_period_end': trial_end,
            'has_erp': has_erp,
            'has_crm': has_crm,
        },
    )
    return sub


def get_tenant_subscription(user: User):
    tenant = get_tenant(user)
    return getattr(tenant, 'subscription', None)


def _is_legacy_trial_active(tenant: User) -> bool:
    status = (getattr(tenant, 'subscription_status', '') or '').lower()
    if status != 'trial':
        return False
    trial_ends_at = getattr(tenant, 'trial_ends_at', None)
    if not trial_ends_at:
        return True
    return timezone.now() < trial_ends_at


def _sync_legacy_status_on_expiry(tenant: User) -> None:
    current_status = (getattr(tenant, 'subscription_status', '') or '').lower()
    if current_status in {'active', 'trial'}:
        tenant.subscription_status = 'expired'
        tenant.subscription_tier = 'FREE'
        tenant.save(update_fields=['subscription_status', 'subscription_tier'])


def get_active_tenant_subscription(user: User):
    subscription = get_tenant_subscription(user)
    if not subscription:
        return None

    now = timezone.now()

    # New billing rule: only Free can be scheduled without payment.
    # Clean up any legacy paid pending plans created by older logic.
    if subscription.pending_plan and normalize_plan_code(getattr(subscription.pending_plan, 'code', 'free')) != 'free':
        subscription.pending_plan = None
        subscription.pending_plan_starts_at = None
        subscription.save(update_fields=['pending_plan', 'pending_plan_starts_at', 'updated_at'])

    # Prepaid behavior: if a next plan was purchased earlier, activate it automatically
    # when its start time arrives.
    if subscription.pending_plan and subscription.pending_plan_starts_at and now >= subscription.pending_plan_starts_at:
        start_time = subscription.pending_plan_starts_at
        subscription.plan = subscription.pending_plan
        subscription.status = 'active'
        subscription.current_period_start = start_time
        subscription.current_period_end = start_time + timedelta(days=days_for_cycle(subscription.billing_cycle))
        subscription.pending_plan = None
        subscription.pending_plan_starts_at = None
        subscription.cancel_at_period_end = False
        subscription.save(update_fields=[
            'plan',
            'status',
            'current_period_start',
            'current_period_end',
            'pending_plan',
            'pending_plan_starts_at',
            'cancel_at_period_end',
            'updated_at',
        ])

    if not subscription.is_valid:
        if subscription.status in {'active', 'trial'}:
            subscription.status = 'past_due'
            subscription.save(update_fields=['status', 'updated_at'])
        _sync_legacy_status_on_expiry(get_tenant(user))
        return None

    return subscription


def get_tenant_plan(user: User):
    subscription = get_active_tenant_subscription(user)
    if subscription and subscription.plan:
        return subscription.plan
    return None


def get_effective_plan_code(user: User) -> str:
    if is_vip_user(user):
        return 'business'

    tenant = get_tenant(user)
    if _is_legacy_trial_active(tenant):
        return 'pro'

    plan = get_tenant_plan(user)
    if plan:
        return normalize_plan_code(plan.code)

    if not _is_legacy_trial_active(tenant):
        tenant_status = (getattr(tenant, 'subscription_status', '') or '').lower()
        if tenant_status != 'active':
            return 'free'

    return normalize_plan_code(getattr(tenant, 'subscription_tier', 'FREE'))


def invalidate_subscription_cache(user: User) -> None:
    tenant = get_tenant(user)
    cache_delete_many(
        tenant_cache_key('subscription', tenant.id, 'entitlements'),
        tenant_cache_key('subscription', tenant.id, 'mw_gate'),
    )


def get_effective_limit(user: User, field_name: str, default: int = -1) -> int:
    if is_vip_user(user):
        if field_name in {'max_team_members', 'max_managers'}:
            return 5
        return -1

    plan = get_tenant_plan(user)
    if not plan:
        return default

    value = getattr(plan, field_name, None)
    if value is None and field_name == 'max_team_members':
        value = getattr(plan, 'max_managers', default)
        
    res = default if value is None else int(value)
    if res == -1:
        return 999
    return res


def get_current_usage(user: User) -> dict[str, int]:
    tenant = get_tenant(user)
    month_start = timezone.now().date().replace(day=1)

    invoices_this_month = SalesInvoice.objects.filter(
        created_by=tenant,
        invoice_date__gte=month_start,
    ).count()

    customers_total = Customer.objects.filter(created_by=tenant).count()
    team_members_total = User.objects.filter(parent=tenant).exclude(id=tenant.id).exclude(role__iexact='employee').exclude(employee_profile__isnull=False).count()
    portal_employees_total = User.objects.filter(parent=tenant).exclude(id=tenant.id).filter(Q(role__iexact='employee') | Q(employee_profile__isnull=False)).distinct().count()

    return {
        'invoices_this_month': invoices_this_month,
        'customers_total': customers_total,
        'team_members_total': team_members_total,
        'portal_employees_total': portal_employees_total,
    }


def can_use_feature(user: User, feature_code: str) -> bool:
    if is_vip_user(user):
        return True

    tenant = get_tenant(user)
    if _is_legacy_trial_active(tenant):
        return True

    plan_code = get_effective_plan_code(user)
    feature_code = (feature_code or '').strip().lower()

    if plan_code in {'pro', 'business'}:
        return True

    free_allowed = {
        'customer_management',
        'basic_invoicing',
    }
    return feature_code in free_allowed


def can_auto_create_inventory_product(user: User) -> bool:
    if is_vip_user(user):
        return True

    return get_effective_plan_code(user) in {'pro', 'business'}


def get_entitlements(user: User) -> dict[str, Any]:
    tenant = get_tenant(user)
    cache_key = tenant_cache_key('subscription', tenant.id, 'entitlements')

    def build_entitlements() -> dict[str, Any]:
        subscription = get_active_tenant_subscription(user)
        plan = subscription.plan if subscription else None
        plan_code = get_effective_plan_code(user)
        vip = is_vip_user(user)
        usage = get_current_usage(user)

        limits = {
            'max_team_members': get_effective_limit(user, 'max_team_members', 0),
            'max_invoices_per_month': get_effective_limit(user, 'max_invoices_per_month', -1),
            'max_customers': get_effective_limit(user, 'max_customers', -1),
        }

        locked_modules = {}
        for module_name, feature_code in MODULE_FEATURES.items():
            locked_modules[module_name] = {
                'feature_code': feature_code,
                'enabled': can_use_feature(user, feature_code),
            }

        surface_flags = get_tenant_entitlements(user)
        return {
            'tenant_id': str(tenant.id),
            'is_vip': vip,
            'has_erp': surface_flags['has_erp'],
            'has_crm': surface_flags['has_crm'],
            'plan': {
                'code': plan_code,
                'name': 'VIP Access' if vip else (getattr(plan, 'name', None) if plan else ('Starter' if plan_code == 'starter' else plan_code.title())),
                'status': 'active' if vip else getattr(subscription, 'status', 'trial' if plan_code == 'starter' else ('expired' if plan_code == 'free' else None)),
                'current_period_end': getattr(subscription, 'current_period_end', None),
                'pending_plan_code': getattr(getattr(subscription, 'pending_plan', None), 'code', None),
                'pending_plan_name': getattr(getattr(subscription, 'pending_plan', None), 'name', None),
                'pending_plan_starts_at': getattr(subscription, 'pending_plan_starts_at', None),
                'cancel_at_period_end': getattr(subscription, 'cancel_at_period_end', False),
                'next_plan_code': 'starter' if getattr(subscription, 'cancel_at_period_end', False) and not getattr(subscription, 'pending_plan', None) else getattr(getattr(subscription, 'pending_plan', None), 'code', None),
                'next_plan_name': 'Starter' if getattr(subscription, 'cancel_at_period_end', False) and not getattr(subscription, 'pending_plan', None) else getattr(getattr(subscription, 'pending_plan', None), 'name', None),
            },
            'limits': limits,
            'usage': usage,
            'locked_modules': locked_modules,
            'can': {
                'inventory': can_use_feature(user, MODULE_FEATURES['inventory']),
                'analytics': can_use_feature(user, MODULE_FEATURES['analytics']),
                'ai_copilot': can_use_feature(user, MODULE_FEATURES['ai_copilot']),
                'integrations': can_use_feature(user, MODULE_FEATURES['integrations']),
                'dashboard': can_use_feature(user, MODULE_FEATURES['dashboard']),
                'reports': can_use_feature(user, MODULE_FEATURES['reports']),
                'forecast': can_use_feature(user, MODULE_FEATURES['forecast']),
                'restock': can_use_feature(user, MODULE_FEATURES['restock']),
                'warehouse': can_use_feature(user, MODULE_FEATURES['warehouse']),
                'item_pnl': can_use_feature(user, MODULE_FEATURES['item_pnl']),
                'stock_ledger': can_use_feature(user, MODULE_FEATURES['stock_ledger']),
                'shortage_management': can_use_feature(user, MODULE_FEATURES['shortage_management']),
                'priority_support': can_use_feature(user, MODULE_FEATURES['priority_support']),
                'team': can_use_feature(user, MODULE_FEATURES['team']),
                'hr_basic': can_use_feature(user, MODULE_FEATURES['hr_basic']),
                'hr_payroll': can_use_feature(user, MODULE_FEATURES['hr_payroll']),
            },
        }

    return cache_get_or_set(cache_key, CACHE_TTL_SHORT, build_entitlements)


def get_limit_exceeded_reason(user: User, resource: str) -> str | None:
    entitlements = get_entitlements(user)
    usage = entitlements['usage']
    limits = entitlements['limits']

    if resource == 'team' and limits['max_team_members'] >= 0 and usage['team_members_total'] >= limits['max_team_members']:
        return 'You have reached your team member limit.'
    return None
