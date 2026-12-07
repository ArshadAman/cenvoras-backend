# HR DRF serializers — fully enhanced for Payroll-Centric HRMS
from decimal import Decimal
from django.utils import timezone
from rest_framework import serializers
from cenvoras.serializer_fields import TenantScopedSerializerMixin

from .models import LATEST_ASSIGNMENT_ORDER
from .models import (
    Department, Designation, Employee, AttendanceRecord,
    LeaveType, LeaveBalance, LeaveApplication,
    SalaryStructure, SalaryComponent, EmployeeSalaryAssignment,
    PayrollRun, Payslip, EmployeeTask, EmployeeQuery, EmployeeNotification,
    EmployeeSalaryHistory, OvertimeRecord, EmployeeAdvanceLoan, LoanRecoveryLog,
    PayrollException, HRDocument, HRMSSettings, EmployeeAllowanceBonus,
    EmployeeTaxDeclaration, Holiday
)


class DepartmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Department
        fields = ['id', 'name', 'lead_ops_enabled', 'created_at']
        read_only_fields = ['id', 'created_at']

    def validate_name(self, value):
        request = self.context.get('request')
        if request and hasattr(request, 'user'):
            tenant = getattr(request.user, 'active_tenant', request.user)
            qs = Department.objects.filter(tenant=tenant, name__iexact=value)
            if self.instance:
                qs = qs.exclude(id=self.instance.id)
            if qs.exists():
                raise serializers.ValidationError("A department with this name already exists.")
        return value


class DesignationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Designation
        fields = ['id', 'name', 'created_at']
        read_only_fields = ['id', 'created_at']

    def validate_name(self, value):
        request = self.context.get('request')
        if request and hasattr(request, 'user'):
            tenant = getattr(request.user, 'active_tenant', request.user)
            qs = Designation.objects.filter(tenant=tenant, name__iexact=value)
            if self.instance:
                qs = qs.exclude(id=self.instance.id)
            if qs.exists():
                raise serializers.ValidationError("A designation with this name already exists.")
        return value


# UAT P1 #11: salary data is visible only to Admin/HR/Accountant (payroll
# operators) and to an employee viewing their own record.
SALARY_VIEW_ROLES = ('admin', 'hr', 'accountant')
SALARY_FIELDS = ('current_ctc', 'salary_details', 'monthly_salary', 'ctc', 'contract_fee')


def can_view_salary(user, employee=None):
    if user is None or not getattr(user, 'is_authenticated', False):
        return True  # internal/system serialisation (tasks, PDFs) — no request user
    role = getattr(user, 'role', None)
    if role in SALARY_VIEW_ROLES:
        return True
    if role == 'employee' and employee is not None and getattr(employee, 'user_id', None) == user.id:
        return True
    return False


class EmployeeSlimSerializer(serializers.ModelSerializer):
    """Lightweight employee serializer for dropdowns and selectors (no salary/TDS/KYC queries)."""
    department_name = serializers.CharField(source='department.name', read_only=True, default='')
    designation_name = serializers.CharField(source='designation.name', read_only=True, default='')

    class Meta:
        model = Employee
        fields = [
            'id', 'employee_code', 'full_name', 'personal_email',
            'department', 'department_name', 'designation', 'designation_name',
            'status', 'employment_type',
        ]


class EmployeeSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    tenant_field_map = {'branch': 'created_by', 'user': None}
    department_name = serializers.CharField(source='department.name', read_only=True)
    designation_name = serializers.CharField(source='designation.name', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True, default='')
    reporting_manager_name = serializers.CharField(source='reporting_manager.full_name', read_only=True, default='')
    current_ctc = serializers.SerializerMethodField()
    # UAT item 1: optional on input; blank/omitted defaults to the company's state in create().
    work_state = serializers.CharField(required=False, allow_blank=True, max_length=100)
    salary_details = serializers.SerializerMethodField()
    kyc_documents = serializers.SerializerMethodField()

    personal_phone = serializers.CharField(
        required=True,
        allow_blank=False,
        max_length=15,
        error_messages={'required': 'Phone number is mandatory.', 'blank': 'Phone number is mandatory.'}
    )
    bank_name = serializers.CharField(
        required=True,
        allow_blank=False,
        max_length=100,
        error_messages={'required': 'Bank name is mandatory.', 'blank': 'Bank name is mandatory.'}
    )
    bank_account_number = serializers.CharField(
        required=True,
        allow_blank=False,
        max_length=20,
        error_messages={'required': 'Bank account number is mandatory.', 'blank': 'Bank account number is mandatory.'}
    )
    bank_ifsc = serializers.CharField(
        required=True,
        allow_blank=False,
        max_length=11,
        error_messages={'required': 'Bank IFSC code is mandatory.', 'blank': 'Bank IFSC code is mandatory.'}
    )
    account_holder_name = serializers.CharField(
        required=True,
        allow_blank=False,
        max_length=255,
        error_messages={'required': 'Account holder name is mandatory.', 'blank': 'Account holder name is mandatory.'}
    )

    class Meta:
        model = Employee
        exclude = ['tenant']
        read_only_fields = ['id', 'employee_code', 'created_at', 'updated_at']

    # ---- UAT P1 items 8/9 (Rudra CA): statutory identifiers ---------------------------
    # The employee form posts uan_number / esi_number / pf_number; the model fields are
    # uan / esi_ip_number / pf_member_id. Accept both so the values are actually saved.
    _ID_ALIASES = {'uan_number': 'uan', 'esi_number': 'esi_ip_number', 'pf_number': 'pf_member_id'}

    def to_internal_value(self, data):
        if hasattr(data, 'copy'):
            data = data.copy()
        for alias, field in self._ID_ALIASES.items():
            if alias in data and field not in data:
                data[field] = data.get(alias)
        if 'pf_member_id' in data and data['pf_member_id']:
            from hr.validators import normalize_pf_number
            data['pf_member_id'] = normalize_pf_number(data['pf_member_id'])
        return super().to_internal_value(data)

    @staticmethod
    def _id_or_none(value, error_fn):
        from hr.validators import clean, is_na
        if is_na(value):
            return 'NA'
        v = clean(value)
        if not v:
            return None
        err = error_fn(v)
        if err:
            raise serializers.ValidationError(err)
        return v

    def validate_pan_number(self, value):
        from hr.validators import pan_error
        return self._id_or_none(value, lambda v: pan_error(v, individual=True))

    def validate_bank_ifsc(self, value):
        from hr.validators import ifsc_error
        v = self._id_or_none(value, ifsc_error)
        if not v:
            raise serializers.ValidationError('Bank IFSC code is mandatory.')
        return v

    def validate_work_state(self, value):
        """UAT R2: only a real Indian state/UT (canonical name); blank = company state."""
        if value is None or not str(value).strip():
            return value
        from hr.services.work_state import canonical_work_state
        name = canonical_work_state(value)
        if name is None:
            raise serializers.ValidationError(
                f'"{str(value).strip()}" is not an Indian state or union territory. '
                'Choose the work state from the list (e.g. Odisha, Karnataka).')
        return name

    def validate_uan(self, value):
        from hr.validators import uan_error
        return self._id_or_none(value, uan_error)

    def validate_esi_ip_number(self, value):
        from hr.validators import esi_ip_error
        return self._id_or_none(value, esi_ip_error)

    def validate_pf_member_id(self, value):
        from hr.validators import is_na, normalize_pf_number, pf_member_error
        if is_na(value):
            return 'NA'
        v = normalize_pf_number(value)
        if not v:
            return None
        err = pf_member_error(v)
        if err:
            raise serializers.ValidationError(err)
        return v

    def _normalize_na_text(self, value):
        from hr.validators import is_na
        if is_na(value):
            return 'NA'
        return value

    def validate_bank_name(self, value):
        return self._normalize_na_text(value)

    def validate_bank_account_number(self, value):
        return self._normalize_na_text(value)

    def validate_account_holder_name(self, value):
        return self._normalize_na_text(value)

    def validate_personal_email(self, value):
        if not value or not str(value).strip():
            return value
        v = str(value).strip().lower()
        request = self.context.get('request')
        tenant = getattr(request.user, 'active_tenant', request.user) if request and hasattr(request, 'user') else None
        if tenant is None and self.instance is not None:
            tenant = self.instance.tenant

        if tenant:
            qs = Employee.objects.filter(tenant=tenant, personal_email__iexact=v)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError("An employee with this personal email already exists in your organization.")

        from django.contrib.auth import get_user_model
        from django.db.models import Q
        User = get_user_model()
        if tenant:
            user_qs = User.objects.filter(
                Q(id=tenant.id) | Q(parent=tenant),
                email__iexact=v,
            )
            if self.instance and self.instance.user_id:
                user_qs = user_qs.exclude(pk=self.instance.user_id)
            if user_qs.exists():
                raise serializers.ValidationError("A user account with this email address already exists in your organization.")

        return v

    def _hrms_settings(self):
        from hr.models import HRMSSettings
        request = self.context.get('request')
        tenant = getattr(request.user, 'active_tenant', request.user) if request and hasattr(request, 'user') else None
        if tenant is None and self.instance is not None:
            tenant = self.instance.tenant
        return HRMSSettings.objects.filter(tenant=tenant).first() if tenant is not None else None

    def validate(self, attrs):
        attrs = super().validate(attrs)
        def cur(name, default=None):
            return attrs.get(name, getattr(self.instance, name, default) if self.instance else default)
        settings_obj = self._hrms_settings()
        pf_on = getattr(settings_obj, 'pf_enabled', True)
        esi_on = getattr(settings_obj, 'esi_enabled', True)
        errors = {}
        is_contract = cur('employment_type') == 'contract'
        if pf_on and not is_contract and cur('pf_member') is True and not cur('uan'):
            errors['uan'] = 'UAN is mandatory for PF members (12 digits).'
        if esi_on and not is_contract and cur('esi_covered', False) and not cur('esi_ip_number'):
            errors['esi_ip_number'] = 'ESI IP number is mandatory for ESI-covered employees (10 digits).'
        doj = attrs.get('date_of_joining')
        from billing.advances import today_ist
        today = today_ist()
        if doj and doj > today:
            errors['date_of_joining'] = "Date of joining cannot be in the future."
        start = getattr(settings_obj, 'company_start_date', None)
        if doj and start and doj < start:
            errors['date_of_joining'] = (
                f"Date of joining can't be before the company start date ({start:%d/%m/%Y}).")
        if errors:
            raise serializers.ValidationError(errors)
        return attrs

    def validate_date_of_birth(self, value):
        if value:
            from django.utils import timezone
            today = timezone.now().date()
            age = today.year - value.year - ((today.month, today.day) < (value.month, value.day))
            if age < 13:
                raise serializers.ValidationError("Employee must be at least 13 years old.")
        return value

    def validate_personal_phone(self, value):
        if value:
            import re
            cleaned = re.sub(r'[\s\-+]', '', str(value))
            if not (10 <= len(cleaned) <= 15 and cleaned.isdigit()):
                raise serializers.ValidationError("Please enter a valid phone number (10 to 11 digits, e.g., 9876543210 or 09876543210).")
        return value

    def _get_latest_assignment(self, obj):
        if hasattr(obj, '_cached_latest_assignment'):
            return obj._cached_latest_assignment
        prefetched = getattr(obj, '_prefetched_objects_cache', {}).get('salary_assignments')
        if prefetched is not None:
            items = list(prefetched)
            latest = max(
                items,
                key=lambda a: (a.effective_from, a.created_at, str(a.id)),
            ) if items else None
        else:
            latest = obj.salary_assignments.order_by(*LATEST_ASSIGNMENT_ORDER).first()
        obj._cached_latest_assignment = latest
        return latest

    def _get_hrms_settings_cached(self, tenant):
        cache_dict = getattr(self, '_hrms_settings_cache', None)
        if cache_dict is None:
            cache_dict = {}
            self._hrms_settings_cache = cache_dict
        tid = getattr(tenant, 'id', tenant)
        if tid not in cache_dict:
            from hr.services.payroll_engine import get_hrms_settings
            cache_dict[tid] = get_hrms_settings(tenant)
        return cache_dict[tid]

    def get_kyc_documents(self, obj):
        kyc_types = ('aadhaar', 'pan', 'marksheet_10th')
        prefetched = getattr(obj, '_prefetched_objects_cache', {}).get('documents')
        if prefetched is not None:
            docs = [d for d in prefetched if d.document_type in kyc_types]
        else:
            docs = obj.documents.filter(document_type__in=kyc_types)
        return [
            {
                'id': str(d.id),
                'document_type': d.document_type,
                'title': d.title,
                'file_name': d.file.name.split('/')[-1] if d.file else '',
                'file_url': d.absolute_file_url or d.file_url or '',
                'created_at': d.created_at,
            }
            for d in docs
        ]

    def get_current_ctc(self, obj):
        if obj.employment_type == 'contract':
            return str(obj.contract_fee or '0.00')
        latest = self._get_latest_assignment(obj)
        if latest:
            return str(latest.monthly_ctc)
        prefetched_hist = getattr(obj, '_prefetched_objects_cache', {}).get('salary_history')
        if prefetched_hist is not None:
            items = list(prefetched_hist)
            latest_hist = max(items, key=lambda h: (h.effective_date, h.created_at)) if items else None
        else:
            latest_hist = obj.salary_history.order_by('-effective_date', '-created_at').first()
        if latest_hist:
            return str(latest_hist.new_salary)
        return '0.00'

    def get_salary_details(self, obj):
        if obj.employment_type == 'contract':
            fee = obj.contract_fee or Decimal('0.00')
            return {
                'is_contract': True,
                'contract_fee': str(fee),
                'monthly_ctc': str(fee),
                'annual_ctc': str((fee * Decimal('12')).quantize(Decimal('0.01'))),
                'gross_salary': str(fee),
                'monthly_gross': str(fee),
                'annual_gross': str((fee * Decimal('12')).quantize(Decimal('0.01'))),
                'estimated_net_salary': str(fee),
                'monthly_net_take_home': str(fee),
                'net_take_home_monthly': str(fee),
                'annual_net_take_home': str((fee * Decimal('12')).quantize(Decimal('0.01'))),
                'net_take_home_annual': str((fee * Decimal('12')).quantize(Decimal('0.01'))),
                'components': {'Contract Fee': str(fee)},
                'earnings': {'Contract Fee': str(fee)},
                'employee_deductions': {'total_deductions': '0.00'},
                'statutory_estimates': {'total_deductions': '0.00'},
                'employer_contributions': {'total_employer_cost': '0.00'},
                'employer_estimates': {'total_employer_cost': '0.00'},
            }
        latest = self._get_latest_assignment(obj)
        if not latest or latest.monthly_ctc <= 0:
            return None
        ctc = latest.monthly_ctc
        components = dict(latest.computed_components or {})
        meta_basic_pct = components.pop('_basic_pct', None)
        meta_hra_pct = components.pop('_hra_pct', None)
        from hr.services.payroll_engine import custom_allowances as _custom_allowances
        pf_wage_flags = components.pop('_pf_wages', None) or []
        components = {k: v for k, v in components.items() if not str(k).startswith('_')}

        basic = Decimal(str(components.get('Basic') or components.get('basic') or (ctc * Decimal('0.50')))).quantize(Decimal('0.01'))
        hra = Decimal(str(components.get('HRA') or components.get('hra') or (basic * Decimal('0.50')))).quantize(Decimal('0.01'))
        da = Decimal(str(components.get('DA') or components.get('da') or '0.00')).quantize(Decimal('0.01'))
        special = Decimal(str(components.get('Special Allowance') or components.get('special_allowance') or (ctc - basic - hra - da))).quantize(Decimal('0.01'))
        try:
            basic_pct_out = Decimal(str(meta_basic_pct)) if meta_basic_pct is not None else (
                (basic * Decimal('100') / ctc).quantize(Decimal('0.01')) if ctc > 0 else Decimal('50.00')
            )
            hra_pct_out = Decimal(str(meta_hra_pct)) if meta_hra_pct is not None else (
                (hra * Decimal('100') / basic).quantize(Decimal('0.01')) if basic > 0 else Decimal('50.00')
            )
        except Exception:
            basic_pct_out = Decimal('50.00')
            hra_pct_out = Decimal('50.00')

        gross = ctc
        from hr.services.payroll_engine import compute_pt, compute_pf, compute_esi, get_hrms_settings
        from hr.services.work_state import resolve_work_state
        import datetime as _dt
        from hr.services.tds_service import compute_dynamic_tds
        hrms = self._get_hrms_settings_cached(obj.tenant)
        pf_parts = compute_pf(basic, hrms)
        esi_parts = compute_esi(gross, hrms)
        epf = pf_parts['employee_pf']
        esi = esi_parts['employee_esi']
        resolved_state = resolve_work_state(employee=obj, tenant=obj.tenant)
        pt = compute_pt(gross, resolved_state, employee=obj, tenant=obj.tenant)

        today = _dt.date.today()
        tds_data = compute_dynamic_tds(obj, gross, today.month, today.year)
        std_ded = tds_data['standard_deduction']
        projected_annual_gross = tds_data['projected_annual_gross']
        annual_ctc = (ctc * Decimal('12')).quantize(Decimal('0.01'))
        taxable = tds_data['net_taxable_income']
        rebate_applied = tds_data['rebate_applied']
        annual_tax = tds_data['total_annual_tax']
        estimated_tds = tds_data['monthly_tds']
        rebate_threshold = tds_data['rebate_threshold']

        total_deductions = epf + esi + pt + estimated_tds
        net_pay = max(Decimal('0.00'), gross - total_deductions)
        annual_net_pay = (net_pay * Decimal('12')).quantize(Decimal('0.01'))

        # Employer contributions — same engine as payroll
        employer_epf = pf_parts['employer_epf']
        employer_eps = pf_parts['employer_eps']
        employer_esi = esi_parts['employer_esi']
        total_employer = employer_epf + employer_eps + employer_esi

        is_rebate = rebate_applied  # True for full rebate or marginal relief
        marginal_relief = bool(tds_data.get('marginal_relief')) or (
            rebate_applied and taxable > rebate_threshold and annual_tax > Decimal('0.00')
        )
        # 87A Nil only from TDS engine — do not widen badge from rebate alone
        nil_tax_87a = bool(tds_data.get('nil_tax_87a'))

        # Clean display dictionary for earnings (Title Case, no duplicate lower/upper keys)
        earnings_dict = {
            'Basic': str(basic),
            'HRA': str(hra),
            'DA': str(da),
            'Special Allowance': str(special),
        }
        core_names = {'basic', 'hra', 'da', 'special allowance', 'special_allowance'}
        for k, v in components.items():
            if k.lower().replace('_', ' ').strip() not in core_names and k not in earnings_dict:
                try:
                    earnings_dict[k] = str(Decimal(str(v)).quantize(Decimal('0.01')))
                except Exception:
                    earnings_dict[k] = str(v)

        # Components dictionary for backwards compatibility
        components_dict = {
            'basic': str(basic),
            'hra': str(hra),
            'da': str(da),
            'special_allowance': str(special),
            **{k: str(v) for k, v in earnings_dict.items() if k not in ['Basic', 'HRA', 'DA', 'Special Allowance']}
        }

        deductions_dict = {
            'employee_pf': str(epf),
            'employee_esi': str(esi),
            'professional_tax': str(pt),
            'monthly_tds': str(estimated_tds),
            'annual_tds': str(annual_tax),
            'total_deductions': str(total_deductions),
        }

        employer_dict = {
            'employer_epf': str(employer_epf),
            'employer_eps': str(employer_eps),
            'employer_esi': str(employer_esi),
            'total_employer_cost': str(total_employer),
            'total_employer_contribution': str(total_employer),
        }

        if nil_tax_87a:
            tds_reason_str = 'Zero tax under Section 87A rebate limit'
        elif marginal_relief:
            excess = taxable - rebate_threshold
            tds_reason_str = f'Marginal Relief applied (Sec 87A): Income exceeds threshold by ₹{excess:,.2f}. Tax capped at excess + 4% cess = ₹{annual_tax:,.2f}/year.'
        else:
            tds_reason_str = tds_data.get('reason') or ''

        tds_dict = {
            'monthly_tds': str(estimated_tds),
            'annual_tax': str(annual_tax),
            'annual_net_tax': str(annual_tax),
            'taxable_income': str(taxable),
            'standard_deduction': str(std_ded),
            'projected_annual_gross': str(projected_annual_gross),
            'rebate_applied': is_rebate,
            'nil_tax_87a': nil_tax_87a,
            'marginal_relief': marginal_relief,
            'reason': tds_reason_str,
        }

        return {
            'monthly_ctc': str(ctc),
            'annual_ctc': str(annual_ctc),
            'gross_salary': str(gross),
            'monthly_gross': str(gross),
            # Contracted annual CTC (12×) — tax projection lives in tds_details.projected_annual_gross
            'annual_gross': str(annual_ctc),
            'projected_annual_gross': str(projected_annual_gross),
            'basic_pct': str(basic_pct_out),
            'hra_pct': str(hra_pct_out),
            'work_state': resolved_state,
            'work_state_resolved': resolved_state,
            'estimated_net_salary': str(net_pay),
            'monthly_net_take_home': str(net_pay),
            'net_take_home_monthly': str(net_pay),
            'annual_net_take_home': str(annual_net_pay),
            'net_take_home_annual': str(annual_net_pay),
            'salary_structure_id': str(latest.salary_structure_id),
            'salary_structure_name': latest.salary_structure.name,
            'effective_from': str(latest.effective_from),
            'components': components_dict,
            'earnings': earnings_dict,
            'pf_wage_components': list(pf_wage_flags),
            # Same source as the PF banner (payroll_engine.custom_allowances on the current assignment).
            'custom_allowances': {k: str(v) for k, v in _custom_allowances(latest).items()},
            # Same-name rule (Rudra): a custom row named like a structure component takes that component's PF flag.
            'structure_components': [{'name': c.name, 'counts_as_pf_wages': bool(c.counts_as_pf_wages or c.is_basic)}
                                     for c in latest.salary_structure.components.all()],
            'employee_deductions': deductions_dict,
            'statutory_estimates': deductions_dict,
            'employer_contributions': employer_dict,
            'employer_estimates': employer_dict,
            'tds_details': tds_dict,
            'tax_regime': obj.tax_regime,
        }

    def to_representation(self, instance):
        """Persist blank work_state from company state so list/detail show PT state."""
        from hr.services.work_state import resolve_work_state
        if not (getattr(instance, 'work_state', None) or '').strip():
            resolved = resolve_work_state(employee=instance, tenant=getattr(instance, 'tenant', None))
            if resolved:
                type(instance).objects.filter(pk=instance.pk).update(work_state=resolved)
                instance.work_state = resolved
        data = super().to_representation(instance)
        data['work_state_resolved'] = resolve_work_state(
            employee=instance, tenant=getattr(instance, 'tenant', None)
        )
        if not can_view_salary(getattr(self.context.get('request'), 'user', None), instance):
            for key in SALARY_FIELDS:
                data.pop(key, None)
            data['salary_hidden'] = True
        # UAT P1 items 8/9: alias keys for the form, and 'Upcoming' for a future joining date.
        for alias, field in self._ID_ALIASES.items():
            data[alias] = data.get(field)
        from billing.advances import today_ist
        doj = getattr(instance, 'date_of_joining', None)
        data['is_upcoming'] = bool(doj and doj > today_ist())
        data['status_display'] = 'Upcoming' if data['is_upcoming'] and instance.status == 'active' else (
            instance.get_status_display() if hasattr(instance, 'get_status_display') else instance.status)
        return data

    def validate_contract_fee(self, value):
        user = getattr(self.context.get('request'), 'user', None)
        if not can_view_salary(user, self.instance):
            if self.instance is not None:
                return self.instance.contract_fee
            return value
        return value

    def validate_date_of_joining(self, value):
        from billing.advances import today_ist
        if value and value > today_ist():
            raise serializers.ValidationError("Date of joining cannot be in the future.")
        # UAT P1 #10: once payroll exists from min(old, new DOJ), a plain edit is blocked.
        inst = self.instance
        if inst is not None and value and inst.date_of_joining and value != inst.date_of_joining:
            from hr.services.doj_correction import employee_has_payroll_from
            if employee_has_payroll_from(inst, min(value, inst.date_of_joining)):
                raise serializers.ValidationError(
                    'Payroll has already been run for this employee from that month. Use "DOJ correction" '
                    '(admin only, with a reason) so locked months stay unchanged and the difference is '
                    'paid or recovered in the next open payroll.')
        return value

    def validate_user(self, value):
        if value:
            if getattr(value, 'parent_id', None) is None or getattr(value, 'role', None) in ('admin', 'hr'):
                raise serializers.ValidationError("Cannot link an Employee record to an Admin, HR, or root tenant owner account.")
            request = self.context.get('request')
            if request and hasattr(request, 'user'):
                tenant = getattr(request.user, 'active_tenant', request.user)
                user_tenant = getattr(value, 'active_tenant', value)
                if user_tenant != tenant and value != tenant:
                    raise serializers.ValidationError("Assigned user does not belong to the active tenant.")
        return value

    def create(self, validated_data):
        salary_data = self.initial_data.get('salary') or self.initial_data.get('salary_assignment')
        declaration_data = self.initial_data.get('tax_declaration')
        # Default work_state from company/tenant state for PT slabs (full name)
        from hr.services.work_state import resolve_work_state
        request = self.context.get('request')
        tenant = getattr(request.user, 'active_tenant', request.user) if request and hasattr(request, 'user') else None
        resolved = resolve_work_state(tenant=tenant, work_state=validated_data.get('work_state'))
        if resolved:
            validated_data['work_state'] = resolved
        employee = super().create(validated_data)
        if employee.employment_type != 'contract':
            self._handle_salary_assignment(employee, salary_data)
            self._handle_tax_declaration(employee, declaration_data)
        self._handle_kyc_documents(employee)
        return employee

    def update(self, instance, validated_data):
        salary_data = self.initial_data.get('salary') or self.initial_data.get('salary_assignment')
        declaration_data = self.initial_data.get('tax_declaration')
        from hr.services.work_state import resolve_work_state
        request = self.context.get('request')
        tenant = getattr(request.user, 'active_tenant', request.user) if request and hasattr(request, 'user') else instance.tenant

        if request and getattr(request.user, 'role', None) == 'employee':
            allowed_fields = {
                'personal_phone', 'address', 'emergency_contact_name',
                'emergency_contact_phone', 'bank_name', 'bank_account_number',
                'bank_ifsc', 'account_holder_name', 'upi_id'
            }
            validated_data = {k: v for k, v in validated_data.items() if k in allowed_fields}
            salary_data = None
            declaration_data = None

        incoming = validated_data.get('work_state', instance.work_state)
        resolved = resolve_work_state(employee=instance, tenant=tenant, work_state=incoming)
        if resolved:
            validated_data['work_state'] = resolved

        old_doj = instance.date_of_joining
        employee = super().update(instance, validated_data)
        new_doj = employee.date_of_joining

        if (old_doj and new_doj and old_doj != new_doj) or (new_doj and employee.salary_assignments.filter(effective_from__gt=timezone.now().date()).exists()):
            from hr.models import EmployeeSalaryAssignment, EmployeeSalaryHistory
            assignments = EmployeeSalaryAssignment.objects.filter(employee=employee).order_by('effective_from', 'created_at')
            if assignments.exists():
                EmployeeSalaryAssignment.objects.filter(employee=employee, effective_from=old_doj).update(effective_from=new_doj)
                earliest = assignments.first()
                if earliest.effective_from > new_doj or assignments.count() == 1:
                    earliest.effective_from = new_doj
                    earliest.save(update_fields=['effective_from'])
                EmployeeSalaryAssignment.objects.filter(employee=employee, effective_from__gt=timezone.now().date()).update(effective_from=new_doj)
            EmployeeSalaryHistory.objects.filter(employee=employee, effective_date=old_doj).update(effective_date=new_doj)
            EmployeeSalaryHistory.objects.filter(employee=employee, effective_date__gt=timezone.now().date()).update(effective_date=new_doj)
            histories = EmployeeSalaryHistory.objects.filter(employee=employee).order_by('effective_date', 'created_at')
            if histories.exists():
                initial_hist = histories.first()
                if initial_hist.effective_date > new_doj or histories.count() == 1:
                    initial_hist.effective_date = new_doj
                    initial_hist.save(update_fields=['effective_date'])

        if employee.employment_type != 'contract':
            if salary_data is not None:
                self._handle_salary_assignment(employee, salary_data)
            if declaration_data is not None:
                self._handle_tax_declaration(employee, declaration_data)
        self._handle_kyc_documents(employee)
        return employee

    def _handle_kyc_documents(self, employee):
        request = self.context.get('request')
        if not request or not hasattr(request, 'FILES'):
            return
        files = request.FILES
        kyc_mappings = [
            ('aadhaar_file', 'aadhaar', 'Aadhaar Card (KYC)'),
            ('pan_file', 'pan', 'PAN Card (KYC)'),
            ('marksheet_file', 'marksheet_10th', '10th Marksheet / Education Certificate (KYC)'),
        ]
        from hr.models import HRDocument
        for field_name, doc_type, default_title in kyc_mappings:
            uploaded_file = files.get(field_name)
            if uploaded_file:
                HRDocument.objects.filter(employee=employee, document_type=doc_type).delete()
                HRDocument.objects.create(
                    tenant=employee.tenant,
                    employee=employee,
                    title=default_title,
                    document_type=doc_type,
                    file=uploaded_file,
                    uploaded_by=request.user if hasattr(request, 'user') and request.user.is_authenticated else None,
                )

    def _handle_salary_assignment(self, employee, salary_data):
        if not can_view_salary(getattr(self.context.get('request'), 'user', None), employee):
            return  # roles that cannot see salary cannot change it either
        if employee.employment_type == 'contract':
            return
        if not salary_data or not isinstance(salary_data, dict):
            # When creating a regular employee without explicit salary payload, assign standard structure from DOJ
            has_existing = employee.salary_assignments.exists()
            if not has_existing:
                salary_data = {
                    'monthly_ctc': Decimal('50000.00'),
                    'effective_from': employee.date_of_joining or timezone.now().date(),
                }
            else:
                return
        monthly_ctc = salary_data.get('monthly_ctc')
        if not monthly_ctc or float(monthly_ctc) <= 0:
            if not employee.salary_assignments.exists():
                monthly_ctc = Decimal('50000.00')
            else:
                return

        ctc = Decimal(str(monthly_ctc)).quantize(Decimal('0.01'))
        effective_from = salary_data.get('effective_from') or employee.date_of_joining or timezone.now().date()
        tenant = employee.tenant

        structure_id = salary_data.get('salary_structure_id') or salary_data.get('salary_structure')
        structure = None
        if structure_id:
            structure = SalaryStructure.objects.filter(id=structure_id, tenant=tenant).first()
        if not structure:
            structure = SalaryStructure.objects.filter(tenant=tenant).first()
            if not structure:
                structure = SalaryStructure.objects.create(
                    tenant=tenant,
                    name="Standard Salary Structure",
                    description="Standard Indian compensation structure"
                )
                SalaryComponent.objects.create(
                    salary_structure=structure, name="Basic", type="earning",
                    component_type="pct_gross", value=Decimal('50.00'), is_basic=True, is_taxable=True, order=1
                )
                SalaryComponent.objects.create(
                    salary_structure=structure, name="HRA", type="earning",
                    component_type="pct_basic", value=Decimal('50.00'), is_basic=False, is_taxable=True, order=2
                )
                SalaryComponent.objects.create(
                    salary_structure=structure, name="Special Allowance", type="earning",
                    component_type="fixed", value=Decimal('0.00'), is_basic=False, is_taxable=True, order=3
                )

        custom_components = salary_data.get('components') or {}
        basic_pct_raw = salary_data.get('basic_pct')
        hra_pct_raw = salary_data.get('hra_pct')
        latest_existing = employee.salary_assignments.order_by(*LATEST_ASSIGNMENT_ORDER).first()
        prev_salary = latest_existing.monthly_ctc if latest_existing else Decimal('0.00')

        if latest_existing:
            # If explicit effective_from is given and strictly after latest_existing, create/update a new future assignment
            if salary_data.get('effective_from') and str(salary_data.get('effective_from')) > str(latest_existing.effective_from):
                assignment, _ = EmployeeSalaryAssignment.objects.get_or_create(
                    tenant=tenant,
                    employee=employee,
                    effective_from=salary_data['effective_from'],
                    defaults={'salary_structure': structure, 'monthly_ctc': ctc}
                )
                assignment.salary_structure = structure
                assignment.monthly_ctc = ctc
                assignment.save(update_fields=['salary_structure', 'monthly_ctc'])
            else:
                # Update the active/latest assignment so current_ctc and salary_details immediately reflect the edit
                assignment = latest_existing
                assignment.salary_structure = structure
                assignment.monthly_ctc = ctc
                eff_target = salary_data.get('effective_from') or employee.date_of_joining
                if eff_target:
                    assignment.effective_from = eff_target
                    assignment.save(update_fields=['salary_structure', 'monthly_ctc', 'effective_from'])
                else:
                    assignment.save(update_fields=['salary_structure', 'monthly_ctc'])
        else:
            assignment = EmployeeSalaryAssignment.objects.create(
                tenant=tenant,
                employee=employee,
                salary_structure=structure,
                effective_from=effective_from,
                monthly_ctc=ctc,
            )

        # Prefer explicit Basic/HRA % from the compensation form (do not mutate shared
        # SalaryStructure — store per-assignment computed_components snapshot).
        computed_from_pct = None
        if basic_pct_raw is not None and str(basic_pct_raw).strip() != '':
            try:
                basic_pct = Decimal(str(basic_pct_raw))
                hra_pct = Decimal(str(hra_pct_raw if hra_pct_raw is not None and str(hra_pct_raw).strip() != '' else '50'))
                basic_amt = (ctc * basic_pct / Decimal('100')).quantize(Decimal('0.01'))
                hra_amt = (basic_amt * hra_pct / Decimal('100')).quantize(Decimal('0.01'))
                # Preserve other fixed allowances from payload when present
                extra = Decimal('0.00')
                extras = {}
                da_val = Decimal('0.00')
                for k, v in (custom_components or {}).items():
                    if str(k).startswith('_'):
                        continue
                    norm = k.strip().lower().replace('_', ' ')
                    if norm in ('basic', 'hra', 'special allowance'):
                        continue
                    try:
                        val = Decimal(str(v)).quantize(Decimal('0.01'))
                    except Exception:
                        continue
                    if val <= 0:
                        continue
                    if norm == 'da':
                        da_val = val
                        continue
                    canon = k.strip()
                    if norm == 'conveyance allowance':
                        canon = 'Conveyance Allowance'
                    elif norm == 'medical allowance':
                        canon = 'Medical Allowance'
                    extras[canon] = str(val)
                    extra += val
                total_fixed = (basic_amt + hra_amt + da_val + extra).quantize(Decimal('0.01'))
                if total_fixed > ctc:
                    raise serializers.ValidationError({
                        'salary': f"Total fixed earnings and allowances (₹{total_fixed}) exceed monthly CTC (₹{ctc}). Fixed earnings cannot exceed monthly CTC."
                    })
                special = max(Decimal('0.00'), ctc - total_fixed).quantize(Decimal('0.01'))
                computed_from_pct = {
                    'Basic': str(basic_amt),
                    'HRA': str(hra_amt),
                    **extras,
                }
                if da_val > 0:
                    computed_from_pct['DA'] = str(da_val)
                # Set after extras so a stale Special Allowance key cannot overwrite
                computed_from_pct['Special Allowance'] = str(special)
                computed_from_pct['_basic_pct'] = str(basic_pct.quantize(Decimal('0.01')))
                computed_from_pct['_hra_pct'] = str(hra_pct.quantize(Decimal('0.01')))
            except serializers.ValidationError:
                raise
            except Exception:
                computed_from_pct = None

        # Custom allowances ticked 'Counts as PF wages (DA / retaining allowance)' (default off).
        _pf_flags = salary_data.get('pf_wage_components')
        if not isinstance(_pf_flags, (list, tuple)):
            # Not sent (older client / other screens): keep the flags already saved.
            _pf_flags = list(((assignment.computed_components or {}) if assignment else {}).get('_pf_wages') or [])
        if computed_from_pct is not None:
            if isinstance(_pf_flags, (list, tuple)):
                computed_from_pct['_pf_wages'] = sorted({str(n).strip() for n in _pf_flags
                                                         if str(n).strip() in computed_from_pct})
            assignment.computed_components = computed_from_pct
            assignment.save(update_fields=['computed_components'])
        elif custom_components:
            computed = {}
            fixed_sum = Decimal('0.00')
            for k, v in custom_components.items():
                if str(k).startswith('_'):
                    continue
                norm_lower = k.strip().lower().replace('_', ' ')
                canonical_name = k.strip()
                if norm_lower == 'basic':
                    canonical_name = 'Basic'
                elif norm_lower == 'hra':
                    canonical_name = 'HRA'
                elif norm_lower == 'da':
                    canonical_name = 'DA'
                elif norm_lower in ('special allowance', 'special_allowance'):
                    canonical_name = 'Special Allowance'

                try:
                    val_dec = Decimal(str(v)).quantize(Decimal('0.01'))
                    computed[canonical_name] = str(val_dec)
                    if canonical_name != 'Special Allowance' and val_dec > 0:
                        fixed_sum += val_dec
                except Exception:
                    computed[canonical_name] = str(v)
            if fixed_sum > ctc:
                raise serializers.ValidationError({
                    'salary': f"Total fixed earnings and allowances (₹{fixed_sum}) exceed monthly CTC (₹{ctc}). Fixed earnings cannot exceed monthly CTC."
                })
            # Derive % metadata for FE reload
            try:
                b = Decimal(str(computed.get('Basic') or 0))
                h = Decimal(str(computed.get('HRA') or 0))
                if ctc > 0 and b > 0:
                    computed['_basic_pct'] = str((b * Decimal('100') / ctc).quantize(Decimal('0.01')))
                    computed['_hra_pct'] = str((h * Decimal('100') / b).quantize(Decimal('0.01'))) if b > 0 else '0.00'
            except Exception:
                pass
            if isinstance(_pf_flags, (list, tuple)):
                computed['_pf_wages'] = sorted({str(n).strip() for n in _pf_flags if str(n).strip() in computed})
            assignment.computed_components = computed
            assignment.save(update_fields=['computed_components'])
        else:
            assignment_serializer = EmployeeSalaryAssignmentSerializer(context=self.context)
            assignment_serializer._compute_components(assignment)

        from hr.models import EmployeeSalaryHistory
        if prev_salary != ctc or not employee.salary_history.exists():
            EmployeeSalaryHistory.objects.create(
                tenant=tenant,
                employee=employee,
                effective_date=assignment.effective_from,
                previous_salary=prev_salary,
                new_salary=ctc,
                salary_structure=structure,
                reason=salary_data.get('reason') or ("Initial salary assignment" if prev_salary == Decimal('0.00') else "Salary revision")
            )

    def _handle_tax_declaration(self, employee, declaration_data):
        if not declaration_data or not isinstance(declaration_data, dict):
            return
        from hr.services.tds_service import get_financial_year_info
        today = timezone.now().date()
        fy_info = get_financial_year_info(today.month, today.year)
        fy_str = declaration_data.get('financial_year') or fy_info['fy_string']
        regime = declaration_data.get('regime') or declaration_data.get('tax_regime') or employee.tax_regime or 'new'

        if regime != employee.tax_regime:
            employee.tax_regime = regime
            employee.save(update_fields=['tax_regime'])

        defaults = {
            'regime': regime,
            'section_80c': Decimal(str(declaration_data.get('section_80c') or 0)),
            'section_80d': Decimal(str(declaration_data.get('section_80d') or 0)),
            'section_24b_home_loan': Decimal(str(declaration_data.get('section_24b_home_loan') or 0)),
            'hra_exemption': Decimal(str(declaration_data.get('hra_exemption') or 0)),
            'other_exemptions': Decimal(str(declaration_data.get('other_exemptions') or 0)),
            'declared_previous_income': Decimal(str(declaration_data.get('declared_previous_income') or 0)),
            'declared_previous_tds': Decimal(str(declaration_data.get('declared_previous_tds') or 0)),
            'proof_submitted': bool(declaration_data.get('proof_submitted', False)),
            'proof_verified': bool(declaration_data.get('proof_verified', False)),
            'notes': declaration_data.get('notes', ''),
        }

        EmployeeTaxDeclaration.objects.update_or_create(
            tenant=employee.tenant,
            employee=employee,
            financial_year=fy_str,
            defaults=defaults,
        )


class EmployeeTaxDeclarationSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)

    class Meta:
        model = EmployeeTaxDeclaration
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at', 'updated_at']


class EmployeeSalaryHistorySerializer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    structure_name = serializers.CharField(source='salary_structure.name', read_only=True, default='')
    approved_by_name = serializers.CharField(source='approved_by.username', read_only=True, default='')

    class Meta:
        model = EmployeeSalaryHistory
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at']


class AttendanceRecordSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)

    class Meta:
        model = AttendanceRecord
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at', 'updated_at']
        validators = []

    def validate(self, attrs):
        employee = attrs.get('employee') or getattr(self.instance, 'employee', None)
        date = attrs.get('date') or getattr(self.instance, 'date', None)
        if date:
            from billing.advances import today_ist
            if date > today_ist():
                raise serializers.ValidationError({
                    'date': "Attendance cannot be marked for future dates."
                })
        if employee and date and employee.date_of_joining:
            if date < employee.date_of_joining:
                raise serializers.ValidationError({
                    'date': f"Attendance date ({date}) cannot be prior to employee joining date ({employee.date_of_joining})."
                })
        return attrs


class LeaveTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeaveType
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_name(self, value):
        request = self.context.get('request')
        if request and hasattr(request, 'user'):
            tenant = getattr(request.user, 'active_tenant', request.user)
            qs = LeaveType.objects.filter(tenant=tenant, name__iexact=value)
            if self.instance:
                qs = qs.exclude(id=self.instance.id)
            if qs.exists():
                raise serializers.ValidationError("A leave type with this name already exists.")
        return value


class LeaveBalanceSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    leave_type_name = serializers.CharField(source='leave_type.name', read_only=True)
    allocated = serializers.SerializerMethodField()
    used = serializers.SerializerMethodField()

    class Meta:
        model = LeaveBalance
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_allocated(self, obj):
        if obj.leave_type and obj.leave_type.annual_entitlement is not None:
            val = float(obj.leave_type.annual_entitlement)
            return int(val) if val.is_integer() else val
        val = float(obj.balance or 0.0)
        return int(val) if val.is_integer() else val

    def get_used(self, obj):
        if hasattr(obj, 'annotated_used_days'):
            approved_sum = obj.annotated_used_days
        else:
            from django.db.models import Sum
            approved_sum = LeaveApplication.objects.filter(
                employee=obj.employee,
                leave_type=obj.leave_type,
                start_date__year=obj.year,
                status='approved'
            ).aggregate(total=Sum('computed_days'))['total']

        entitlement_diff = 0.0
        if obj.leave_type and obj.leave_type.annual_entitlement is not None and obj.balance is not None:
            entitlement_diff = max(0.0, float(obj.leave_type.annual_entitlement) - float(obj.balance))

        val = max(float(approved_sum or 0.0), entitlement_diff)
        return int(val) if val.is_integer() else val


class LeaveApplicationSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    leave_type_name = serializers.CharField(source='leave_type.name', read_only=True)

    class Meta:
        model = LeaveApplication
        exclude = ['tenant']
        read_only_fields = ['id', 'computed_days', 'lwp_days', 'applied_at', 'updated_at', 'status']

    def validate(self, data):
        start = data.get('start_date') or (self.instance.start_date if self.instance else None)
        end = data.get('end_date') or (self.instance.end_date if self.instance else None)
        employee = data.get('employee') or (self.instance.employee if self.instance else None)
        request = self.context.get('request')
        if not employee and request and getattr(request.user, 'role', None) == 'employee':
            from hr.models import Employee
            user = request.user
            tenant = getattr(user, 'active_tenant', user)
            employee = Employee.objects.filter(tenant=tenant, user=user).first()
            if not employee:
                employee = Employee.objects.filter(tenant=tenant, personal_email=user.email).first()
            if employee:
                data['employee'] = employee

        reason = data.get('reason') if 'reason' in data else (self.instance.reason if self.instance else None)

        if not reason or not str(reason).strip():
            raise serializers.ValidationError({"reason": "A reason is required when applying for leave."})

        if start and end and start > end:
            raise serializers.ValidationError({"end_date": "End date must be on or after start date."})

        if employee and employee.date_of_joining and start:
            if start < employee.date_of_joining:
                raise serializers.ValidationError({
                    "start_date": f"Leave cannot be applied for dates before employee joining date ({employee.date_of_joining:%d-%m-%Y})."
                })

        if employee and start and end:
            overlap_qs = LeaveApplication.objects.filter(
                employee=employee,
                status__in=['approved', 'pending'],
                start_date__lte=end,
                end_date__gte=start,
            )
            if self.instance:
                overlap_qs = overlap_qs.exclude(pk=self.instance.pk)
            overlapping = overlap_qs.select_related('leave_type').first()
            if overlapping:
                lt_name = overlapping.leave_type.name if overlapping.leave_type else 'Leave'
                status_label = "approved" if overlapping.status == "approved" else "existing pending"
                raise serializers.ValidationError({
                    "start_date": f"This leave request overlaps with an {status_label} leave from {overlapping.start_date:%d-%m-%Y} to {overlapping.end_date:%d-%m-%Y} ({lt_name})."
                })

        return data


def same_date_assignment_warnings(employee, effective_from, exclude_pk=None):
    """Shared (#230): warning when the employee already has an assignment with this effective date."""
    import datetime as _dt
    if isinstance(effective_from, str):
        effective_from = _dt.date.fromisoformat(effective_from[:10])
    qs = EmployeeSalaryAssignment.objects.filter(employee=employee, effective_from=effective_from)
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    if not qs.exists():
        return []
    return [f'This replaces the assignment effective {effective_from:%d-%m-%Y}. '
            'Payroll uses the most recently saved assignment for that date.']


class SalaryComponentSerializer(serializers.ModelSerializer):
    class Meta:
        model = SalaryComponent
        fields = [
            'id', 'name', 'type', 'component_type', 'calculation_base',
            'is_basic', 'counts_as_pf_wages', 'value', 'percentage', 'is_taxable',
            'pf_applicable', 'esi_applicable', 'pt_applicable', 'tds_applicable',
            'employee_contribution_pct', 'employer_contribution_pct',
            'is_active', 'order'
        ]
        read_only_fields = ['id']


class SalaryStructureSerializer(serializers.ModelSerializer):
    components = SalaryComponentSerializer(many=True, required=False)

    class Meta:
        model = SalaryStructure
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_name(self, value):
        request = self.context.get('request')
        if request and hasattr(request, 'user'):
            tenant = getattr(request.user, 'active_tenant', request.user)
            qs = SalaryStructure.objects.filter(tenant=tenant, name__iexact=value)
            if self.instance:
                qs = qs.exclude(id=self.instance.id)
            if qs.exists():
                raise serializers.ValidationError("A salary structure with this name already exists.")
        return value

    def validate(self, data):
        components_data = self.initial_data.get('components', None)
        if components_data is not None:
            basics = [c for c in components_data if c.get('is_basic') is True]
            if len(basics) != 1:
                raise serializers.ValidationError("Exactly one component must be designated as the Basic component.")
        return data

    def create(self, validated_data):
        components_data = validated_data.pop('components', None)
        if components_data is None:
            components_data = self.initial_data.get('components', [])
        structure = SalaryStructure.objects.create(**validated_data)
        for comp in components_data:
            if isinstance(comp, dict):
                SalaryComponent.objects.create(salary_structure=structure, **comp)
        return structure

    def update(self, instance, validated_data):
        components_data = validated_data.pop('components', None)
        if components_data is None and 'components' in self.initial_data:
            components_data = self.initial_data.get('components', [])
        instance.name = validated_data.get('name', instance.name)
        instance.description = validated_data.get('description', instance.description)
        instance.save()

        if components_data is not None:
            instance.components.all().delete()
            for comp in components_data:
                if isinstance(comp, dict):
                    SalaryComponent.objects.create(salary_structure=instance, **comp)
        return instance


class EmployeeSalaryAssignmentSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    salary_structure_name = serializers.CharField(source='salary_structure.name', read_only=True)

    class Meta:
        model = EmployeeSalaryAssignment
        exclude = ['tenant']
        read_only_fields = ['id', 'computed_components', 'ctc_scaling_confirmation', 'created_at', 'updated_at']

    def validate_employee(self, value):
        request = self.context.get('request')
        if request and hasattr(request, 'user'):
            tenant = getattr(request.user, 'active_tenant', request.user)
            if value.tenant != tenant:
                raise serializers.ValidationError("Employee does not belong to the active tenant.")
        return value

    def _same_date_warning(self, assignment):
        """Warn (not block) when another assignment already has this effective date: the newest one wins."""
        w = same_date_assignment_warnings(assignment.employee, assignment.effective_from, exclude_pk=assignment.pk)
        if w:
            self._warnings = w

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if getattr(self, '_warnings', None):
            data['warnings'] = self._warnings
        return data

    def create(self, validated_data):
        assignment = super().create(validated_data)
        self._compute_components(assignment)
        self._log_salary_history(assignment, previous_salary=Decimal('0.00'), reason="Initial salary structure assignment")
        self._same_date_warning(assignment)
        return assignment

    def update(self, instance, validated_data):
        old_ctc = instance.monthly_ctc
        old_date = instance.effective_from
        assignment = super().update(instance, validated_data)
        if assignment.effective_from != old_date:
            self._same_date_warning(assignment)
        self._compute_components(assignment)
        if old_ctc != assignment.monthly_ctc:
            self._log_salary_history(assignment, previous_salary=old_ctc, reason="Salary revision / increment")
        return assignment

    def _log_salary_history(self, assignment, previous_salary, reason):
        from hr.models import EmployeeSalaryHistory
        EmployeeSalaryHistory.objects.create(
            tenant=assignment.tenant,
            employee=assignment.employee,
            effective_date=assignment.effective_from,
            previous_salary=previous_salary,
            new_salary=assignment.monthly_ctc,
            salary_structure=assignment.salary_structure,
            reason=reason,
        )

    def _compute_components(self, assignment):
        ctc = Decimal(str(assignment.monthly_ctc))
        components = assignment.salary_structure.components.filter(is_active=True)

        basic_comp = next((c for c in components if c.is_basic), None)
        if not basic_comp:
            raise serializers.ValidationError("Salary structure must have a basic component.")

        computed = {}
        if basic_comp.component_type == 'fixed':
            basic_value = Decimal(str(basic_comp.value))
        else:
            basic_value = ctc * (Decimal(str(basic_comp.value)) / Decimal('100.0'))

        total_earnings = Decimal('0.0')
        for comp in components:
            if comp.component_type == 'fixed':
                val = Decimal(str(comp.value))
            elif comp.component_type == 'pct_gross' or comp.component_type == 'pct_ctc':
                val = ctc * (Decimal(str(comp.value)) / Decimal('100.0'))
            elif comp.component_type == 'pct_basic':
                val = basic_value * (Decimal(str(comp.value)) / Decimal('100.0'))
            else:
                val = Decimal('0.0')

            computed[comp.name] = str(round(val, 2))
            if comp.type == 'earning':
                total_earnings += val

        # Balancing component: If total earnings < ctc, allocate remainder to Special Allowance
        if total_earnings < ctc:
            existing_sa = Decimal(str(computed.get('Special Allowance', '0.00')))
            if 'Special Allowance' not in computed or existing_sa == Decimal('0.00'):
                computed['Special Allowance'] = str(round(ctc - total_earnings, 2))

        assignment.computed_components = computed
        assignment.save(update_fields=['computed_components'])


class OvertimeRecordSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    approved_by_name = serializers.CharField(source='approved_by.username', read_only=True, default='')

    class Meta:
        model = OvertimeRecord
        exclude = ['tenant']
        read_only_fields = ['id', 'amount', 'created_at', 'updated_at', 'approved_by']


class EmployeeAdvanceLoanSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    disbursed_by_name = serializers.CharField(source='disbursed_by.username', read_only=True, default='')

    class Meta:
        model = EmployeeAdvanceLoan
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at', 'updated_at', 'disbursed_by']

    def create(self, validated_data):
        if not validated_data.get('outstanding_balance'):
            validated_data['outstanding_balance'] = validated_data['original_amount']
        return super().create(validated_data)


class LoanRecoveryLogSerializer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='loan.employee.full_name', read_only=True)
    loan_type = serializers.CharField(source='loan.record_type', read_only=True)

    class Meta:
        model = LoanRecoveryLog
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at']


class PayrollExceptionSerializer(serializers.ModelSerializer):
    employee_name = serializers.CharField(source='employee.full_name', read_only=True, default='General')
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True, default='')

    class Meta:
        model = PayrollException
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at']


class PayrollRunSerializer(serializers.ModelSerializer):
    approved_by_name = serializers.CharField(source='approved_by.username', read_only=True, default='')
    paid_by_name = serializers.CharField(source='paid_by.username', read_only=True, default='')
    locked_by_name = serializers.CharField(source='locked_by.username', read_only=True, default='')
    reopened_by_name = serializers.CharField(source='reopened_by.username', read_only=True, default='')
    payment_account_name = serializers.CharField(source='payment_account.name', read_only=True, default='')
    critical_exceptions_count = serializers.SerializerMethodField()
    warning_exceptions_count = serializers.SerializerMethodField()
    employee_count = serializers.SerializerMethodField()

    class Meta:
        model = PayrollRun
        exclude = ['tenant']
        read_only_fields = [
            'id', 'status', 'total_gross', 'total_deductions', 'total_net',
            'total_employer_contributions', 'approved_at', 'approved_by',
            'paid_at', 'paid_by', 'locked_at', 'locked_by', 'finalised_at',
            'is_reopened', 'reopened_at', 'reopened_by', 'reopen_history',
            'tds_deposited_at', 'pf_deposited_at', 'esi_deposited_at',
            'created_at', 'updated_at'
        ]

    def get_critical_exceptions_count(self, obj):
        if hasattr(obj, 'annotated_critical_exceptions_count'):
            return obj.annotated_critical_exceptions_count
        return obj.exceptions.filter(severity='critical', is_resolved=False).count()

    def get_warning_exceptions_count(self, obj):
        if hasattr(obj, 'annotated_warning_exceptions_count'):
            return obj.annotated_warning_exceptions_count
        return obj.exceptions.filter(severity='warning', is_resolved=False).count()

    def get_employee_count(self, obj):
        if hasattr(obj, 'annotated_employee_count'):
            return obj.annotated_employee_count
        return obj.payslips.count()

    def validate(self, data):
        request = self.context.get('request')
        if request and hasattr(request, 'user'):
            tenant = getattr(request.user, 'active_tenant', request.user)
            month = data.get('month', getattr(self.instance, 'month', None))
            year = data.get('year', getattr(self.instance, 'year', None))

            if month and year:
                from billing.advances import today_ist
                today = today_ist()
                if (year > today.year) or (year == today.year and month > today.month):
                    raise serializers.ValidationError(
                        f"Cannot create payroll cycle for {month}/{year}. "
                        f"Payroll cycles cannot be created ahead of time for future months (current period: {today.month}/{today.year})."
                    )

            # Disallow duplicate payroll runs for the same period
            qs = PayrollRun.objects.filter(tenant=tenant, month=month, year=year)
            if self.instance:
                qs = qs.exclude(id=self.instance.id)
            if qs.exists():
                raise serializers.ValidationError(f"A payroll run for month {month}/{year} already exists.")
        return data


class PayslipSerializer(serializers.ModelSerializer):
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    department_name = serializers.CharField(source='employee.department.name', read_only=True, default='')
    designation_name = serializers.CharField(source='employee.designation.name', read_only=True, default='')
    branch_name = serializers.CharField(source='employee.branch.name', read_only=True, default='')
    bank_name = serializers.CharField(source='employee.bank_name', read_only=True, default='')
    bank_account_number = serializers.CharField(source='employee.bank_account_number', read_only=True, default='')
    bank_ifsc = serializers.CharField(source='employee.bank_ifsc', read_only=True, default='')
    pan_number = serializers.CharField(source='employee.pan_number', read_only=True, default='')
    uan = serializers.CharField(source='employee.uan', read_only=True, default='')
    month = serializers.IntegerField(source='payroll_run.month', read_only=True)
    year = serializers.IntegerField(source='payroll_run.year', read_only=True)
    payroll_run_status = serializers.CharField(source='payroll_run.status', read_only=True)

    earnings_breakdown = serializers.SerializerMethodField()
    deductions_breakdown = serializers.SerializerMethodField()
    attendance_summary = serializers.SerializerMethodField()
    employer_contributions = serializers.SerializerMethodField()
    deduction_reasons = serializers.SerializerMethodField()
    lop_amount = serializers.SerializerMethodField()

    class Meta:
        model = Payslip
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at']

    def get_earnings_breakdown(self, obj):
        eb = dict(obj.earnings or {})
        if not eb and obj.gross_salary > 0:
            eb['Base Earnings'] = str(obj.gross_salary)
        if obj.overtime_amount > 0 and 'Overtime' not in eb:
            eb['Overtime'] = str(obj.overtime_amount)
        return eb

    def get_deductions_breakdown(self, obj):
        db = dict(obj.deductions or {})
        # Ensure standard statutory items are present if calculated on payslip
        if obj.employee_pf > 0 and 'PF' not in db and 'Provident Fund (PF)' not in db:
            db['Provident Fund (PF)'] = str(obj.employee_pf)
        if obj.employee_esi > 0 and 'ESI' not in db:
            db['ESI'] = str(obj.employee_esi)
        # Always display Professional Tax (PT) line
        if 'PT' not in db and 'Professional Tax (PT)' not in db:
            db['Professional Tax (PT)'] = str(obj.professional_tax or '0.00')
        # Always display Income Tax (TDS) line
        if 'TDS' not in db and 'Income Tax (TDS)' not in db:
            db['Income Tax (TDS)'] = str(obj.tds or '0.00')
        if obj.advance_recovery > 0 and 'Salary Advance Recovery' not in db:
            db['Salary Advance Recovery'] = str(obj.advance_recovery)
        if obj.loan_recovery > 0 and 'Loan Recovery' not in db:
            db['Loan Recovery'] = str(obj.loan_recovery)

        # Show Loss of Pay (LOP) line when unpaid leaves exist
        lop_amt = self.get_lop_amount(obj)
        if obj.lop_days > 0 or (lop_amt and float(lop_amt) > 0):
            db['Loss of Pay (LOP)'] = str(lop_amt or '0.00')
        else:
            db.pop('Loss of Pay (LOP)', None)
            db.pop('LOP', None)

        # Fallback if total_deductions > 0 but db is still empty
        if not db and obj.total_deductions > 0:
            db['Statutory / Payroll Deductions'] = str(obj.total_deductions)
        return db

    def get_deduction_reasons(self, obj):
        reasons = {}
        raw_reasons = obj.deduction_reasons or {}
        # Normalize any nested dictionary structures into clear strings
        for k, v in raw_reasons.items():
            if isinstance(v, dict):
                reasons[k] = v.get('reason') or v.get('amount') or str(v)
            else:
                reasons[k] = str(v)

        # Provide human-friendly explanations for standard deductions if missing
        if obj.employee_pf > 0:
            reasons.setdefault('PF', "Employee statutory 12.00% Provident Fund contribution on Basic salary")
            reasons.setdefault('Provident Fund (PF)', "Employee statutory 12.00% Provident Fund contribution on Basic salary")
        if obj.employee_esi > 0:
            reasons.setdefault('ESI', "Employee statutory 0.75% State Insurance contribution on gross earnings")
        if obj.tds >= 0:
            reasons.setdefault('TDS', "Monthly income tax withholding deducted under Section 192")
            reasons.setdefault('Income Tax (TDS)', "Monthly income tax withholding deducted under Section 192")
        if obj.professional_tax >= 0:
            reasons.setdefault('PT', "State statutory Professional Tax slab deduction")
            reasons.setdefault('Professional Tax (PT)', "State statutory Professional Tax slab deduction")
        if obj.advance_recovery > 0:
            reasons.setdefault('Salary Advance Recovery', "Monthly installment recovered against active salary advance")
        if obj.loan_recovery > 0:
            reasons.setdefault('Loan Recovery', "Monthly personal loan recovery installment")
        if obj.lop_days > 0:
            reasons.setdefault(
                'Loss of Pay (LOP)',
                f"{obj.lop_days} day(s) unpaid leave / absence docked from monthly salary based on {obj.total_working_days} working days"
            )
        return reasons

    def get_attendance_summary(self, obj):
        return {
            'working_days': obj.total_working_days,
            'present_days': float(obj.present_days),
            'paid_leaves': float(obj.paid_leave_days),
            'unpaid_leaves': float(obj.lop_days),
            'absent_days': float(obj.absent_days),
            'overtime_hours': float(obj.overtime_hours),
            'overtime_amount': float(obj.overtime_amount),
        }

    def get_employer_contributions(self, obj):
        return {
            'Employer EPF': str(obj.employer_epf or obj.employer_pf),
            'Employer EPS': str(obj.employer_eps),
            'Employer ESI': str(obj.employer_esi),
            'Total Employer Benefits': str(obj.employer_total_contribution),
        }

    def get_lop_amount(self, obj):
        """
        Docked amount = monthly CTC × lop_days / total_working_days.
        Prefer value persisted at payroll compute time in deduction_reasons.
        """
        raw = (obj.deduction_reasons or {}).get('Loss of Pay (LOP)')
        if isinstance(raw, dict) and raw.get('amount') is not None:
            try:
                return str(Decimal(str(raw['amount'])).quantize(Decimal('0.01')))
            except Exception:
                pass
        if obj.lop_days > 0 and obj.total_working_days:
            working_days = Decimal(str(obj.total_working_days))
            lop_days = Decimal(str(obj.lop_days))
            prefetched = getattr(obj.employee, '_prefetched_objects_cache', {}).get('salary_assignments')
            if prefetched is not None:
                items = list(prefetched)
                assignment = max(items, key=lambda a: (a.effective_from, a.created_at, str(a.id))) if items else None
            else:
                assignment = obj.employee.salary_assignments.order_by(*LATEST_ASSIGNMENT_ORDER).first()
            if assignment and working_days > 0:
                ctc = Decimal(str(assignment.monthly_ctc or 0))
                return str((ctc * lop_days / working_days).quantize(Decimal('0.01')))
        return '0.00'


class HRDocumentSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True, default='')
    uploaded_by_name = serializers.CharField(source='uploaded_by.username', read_only=True, default='')

    class Meta:
        model = HRDocument
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at', 'uploaded_by']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        url = instance.absolute_file_url or instance.file_url or (instance.file.url if instance.file else '')
        data['file_url'] = url
        data['file'] = url
        return data

    def validate_employee(self, employee):
        request = self.context.get('request')
        if not request:
            return employee
        tenant = getattr(request.user, 'active_tenant', request.user)
        if employee.tenant_id != getattr(tenant, 'id', None):
            raise serializers.ValidationError('Employee does not belong to this account.')
        return employee

    def validate(self, attrs):
        file_obj = attrs.get('file')
        file_url = attrs.get('file_url')
        if not file_obj and not file_url and not self.instance:
            raise serializers.ValidationError({'file': 'Upload a file or provide a document URL.'})
        if file_obj is not None:
            # Soft size guard (10 MB) — clear 400 instead of MEDIA/server 500
            size = getattr(file_obj, 'size', None)
            if size is not None and size > 10 * 1024 * 1024:
                raise serializers.ValidationError({'file': 'File too large (max 10 MB).'})
        return attrs

    def create(self, validated_data):
        try:
            return super().create(validated_data)
        except Exception as exc:
            raise serializers.ValidationError(
                {'file': f'Could not save document: {exc}'}
            ) from exc


class HRMSSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = HRMSSettings
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_salary_rounding(self, value):
        mapping = {
            'nearest_1': 'nearest_one',
            'nearest_10': 'nearest_ten',
            'exact_2': 'exact',
        }
        return mapping.get(value, value)

    def validate_lop_calculation_rule(self, value):
        mapping = {
            'exclude_sat_sun': 'working_days_5',
            '5_day_week': 'working_days_5',
        }
        return mapping.get(value, value)


class EmployeeTaskSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    assigned_by_name = serializers.CharField(source='assigned_by.username', read_only=True)

    class Meta:
        model = EmployeeTask
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at', 'assigned_by']


class EmployeeQuerySerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    resolved_by_name = serializers.CharField(source='resolved_by.username', read_only=True)

    class Meta:
        model = EmployeeQuery
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at', 'resolved_by']


class EmployeeNotificationSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.username', read_only=True)

    class Meta:
        model = EmployeeNotification
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'created_by', 'tenant']


class EmployeeAllowanceBonusSerializer(TenantScopedSerializerMixin, serializers.ModelSerializer):
    default_tenant_field = 'tenant'
    employee_name = serializers.CharField(source='employee.full_name', read_only=True)
    employee_code = serializers.CharField(source='employee.employee_code', read_only=True)
    record_type_display = serializers.CharField(source='get_record_type_display', read_only=True)

    class Meta:
        model = EmployeeAllowanceBonus
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at', 'updated_at']


class HolidaySerializer(serializers.ModelSerializer):
    class Meta:
        model = Holiday
        fields = ['id', 'name', 'date', 'description', 'is_optional', 'created_at']
        read_only_fields = ['id', 'created_at']
