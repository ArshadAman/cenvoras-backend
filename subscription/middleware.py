from django.http import JsonResponse

from cenvoras.cache_utils import CACHE_TTL_MEDIUM, cache_get_or_set, tenant_cache_key
from .services import (
    can_use_feature,
    get_effective_plan_code,
    get_tenant_entitlements,
    is_vip_user,
)


class SubscriptionAccessMiddleware:
    """
    Enforces plan-gated API access on the backend so frontend-only locks cannot be bypassed.
    """

    # Free plan: only these API surfaces stay unlocked.
    FREE_ALLOWED_PREFIXES = (
        '/api/subscription/',
        '/api/users/profile/',
        '/api/users/profile/update/',
        '/api/users/profile/setup/',
        '/api/billing/sales-invoices/',
        '/api/billing/customers/',
        '/api/billing/payments/',
    )

    CRM_PREFIXES = ('/api/crm/', '/api/lead-ops/')
    CRM_PUBLIC_EXEMPT = ('/api/crm/health/', '/api/crm/public/', '/api/crm/webhooks/')
    ERP_ONLY_PREFIXES = ('/api/billing/', '/api/inventory/', '/api/ledger/')

    # Route-based feature checks (ordered from specific to generic).
    FEATURE_RULES = (
        ('/api/analytics/ml-predictions/', 'sales_forecast'),
        ('/api/inventory/warehouses/', 'multi_warehouse'),
        ('/api/reports/profit-loss/', 'item_wise_pnl'),
        ('/api/reports/stock-ledger/', 'stock_ledger'),
        ('/api/reports/shortage/', 'shortage_management'),
        ('/api/reports/', 'advanced_reports'),
        ('/api/integration/', 'integrations'),
        ('/api/analytics/', 'advanced_analytics'),
        ('/api/inventory/', 'inventory_core'),
        ('/api/hr/payroll-runs/', 'hr_payroll'),
        ('/api/hr/payslips/', 'hr_payroll'),
        ('/api/hr/', 'hr_basic'),
    )

    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _normalize(path: str) -> str:
        if not path:
            return '/'
        return path if path.endswith('/') else f'{path}/'

    @classmethod
    def _path_matches_prefix(cls, path: str, prefix: str) -> bool:
        return cls._normalize(path).startswith(cls._normalize(prefix))

    def _free_route_allowed(self, path: str) -> bool:
        return any(self._path_matches_prefix(path, prefix) for prefix in self.FREE_ALLOWED_PREFIXES)

    def _required_feature_for_path(self, path: str):
        for prefix, feature_code in self.FEATURE_RULES:
            if self._path_matches_prefix(path, prefix):
                return feature_code
        return None

    def _forbidden(self, code: str, message: str, path: str):
        return JsonResponse(
            {
                'error': 'Access denied by subscription policy.',
                'code': code,
                'message': message,
                'path': path,
            },
            status=403,
        )

    def __call__(self, request):
        path = request.path or '/'

        # Non-API traffic is ignored.
        if not path.startswith('/api/'):
            return self.get_response(request)

        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated:
            cached = getattr(request, '_cached_jwt_auth', None)
            if cached is not None:
                user = cached[0]
                request.user = user
            else:
                try:
                    from rest_framework_simplejwt.authentication import JWTAuthentication
                    auth_result = JWTAuthentication().authenticate(request)
                    if auth_result:
                        user = auth_result[0]
                        request.user = user
                        request._cached_jwt_auth = auth_result
                except Exception:
                    pass
        if not user or not user.is_authenticated:
            return self.get_response(request)

        if getattr(user, 'is_superuser', False):
            return self.get_response(request)

        if is_vip_user(user):
            return self.get_response(request)

        tenant = getattr(user, 'active_tenant', user)
        required_feature = self._required_feature_for_path(path)

        def _build_gate_snapshot():
            entitlements_val = get_tenant_entitlements(user)
            perpetual_lic = getattr(tenant, 'perpetual_license', None)
            amc_state_val = perpetual_lic.get_amc_state() if perpetual_lic is not None else None
            plan_code_val = get_effective_plan_code(user)
            feature_map = {
                fc: can_use_feature(user, fc)
                for _, fc in self.FEATURE_RULES
            }
            return {
                'entitlements': entitlements_val,
                'amc_state': amc_state_val,
                'plan_code': plan_code_val,
                'features': feature_map,
            }

        gate_key = tenant_cache_key('subscription', getattr(tenant, 'id', user.id), 'mw_gate')
        snapshot = cache_get_or_set(gate_key, CACHE_TTL_MEDIUM, _build_gate_snapshot)

        # Strict ERP vs CRM surface entitlement gate (non-bypassable)
        entitlements = snapshot['entitlements']
        is_crm_route = any(self._path_matches_prefix(path, p) for p in self.CRM_PREFIXES)
        is_crm_public = any(self._path_matches_prefix(path, p) for p in self.CRM_PUBLIC_EXEMPT)
        if is_crm_route and not is_crm_public and not entitlements.get('has_crm'):
            return self._forbidden(
                code='CRM_UPGRADE_REQUIRED',
                message='Your subscription does not include Cenvora CRM. Upgrade to CRM or ERP + CRM Bundle.',
                path=path,
            )

        is_erp_route = any(self._path_matches_prefix(path, p) for p in self.ERP_ONLY_PREFIXES)
        if is_erp_route and not entitlements.get('has_erp'):
            return self._forbidden(
                code='ERP_UPGRADE_REQUIRED',
                message='Your subscription does not include Cenvora ERP. Upgrade to ERP or ERP + CRM Bundle.',
                path=path,
            )

        # Task 5.1: Check Perpetual License & AMC enforcement
        amc_state = snapshot['amc_state']
        amc_warning_header = None
        if amc_state == 'amc_locked':
            is_write = request.method in ('POST', 'PUT', 'PATCH', 'DELETE')
            is_exempt = (
                self._path_matches_prefix(path, '/api/subscription/')
                or self._path_matches_prefix(path, '/api/users/backup/')
            )
            if is_write and not is_exempt:
                return self._forbidden(
                    code='amc_locked',
                    message='AMC has expired beyond the 30-day grace period. Read-only & data backup access remain available; renew AMC to resume creating/editing records.',
                    path=path,
                )
        elif amc_state == 'grace_warning':
            amc_warning_header = 'grace_warning'

        plan_code = snapshot['plan_code']

        # Free plan hard gate.
        if plan_code == 'free' and not self._free_route_allowed(path):
            return self._forbidden(
                code='plan_locked',
                message='Your Free plan can access only Sales Invoices, Customers, Payments, and Profile.',
                path=path,
            )

        # Feature gate for all paid tiers (and free where applicable).
        if required_feature and not snapshot['features'].get(required_feature, False):
            return self._forbidden(
                code='feature_locked',
                message=f'This route requires feature: {required_feature}.',
                path=path,
            )

        response = self.get_response(request)
        if amc_warning_header:
            response['X-Cenvora-AMC-Status'] = amc_warning_header
        return response
