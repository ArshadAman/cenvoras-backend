from hr.models import LATEST_ASSIGNMENT_ORDER  # same tie-break as the Employees list
import datetime
import calendar
from decimal import Decimal
from django.db import transaction
from django.db.models import Q
from hr.models import (
    PayrollRun, Employee, Payslip, AttendanceRecord,
    EmployeeSalaryAssignment, ProfessionalTaxSlab,
    OvertimeRecord, EmployeeAdvanceLoan, HRMSSettings,
    EmployeeAllowanceBonus, LeaveApplication
)
from .exceptions_service import scan_payroll_exceptions
from .tds_service import compute_dynamic_tds, compute_tax_on_income


def get_hrms_settings(tenant):
    """Retrieve or create default tenant HRMS configuration."""
    settings, _ = HRMSSettings.objects.get_or_create(tenant=tenant)
    return settings


def apply_rounding(amount, rounding_rule='nearest_one'):
    """
    Rounds an amount according to tenant HRMSSettings.salary_rounding:
    - 'nearest_one': Rounds to the nearest ₹1 (e.g., 23800.40 -> 23800.00, 23800.50 -> 23801.00)
    - 'nearest_ten': Rounds to the nearest ₹10 (e.g., 23804.00 -> 23800.00, 23806.00 -> 23810.00)
    - 'exact': Keeps exact 2 decimal places.
    """
    amt = Decimal(str(amount))
    if rounding_rule == 'nearest_ten':
        val = round(float(amt) / 10.0) * 10
        return Decimal(str(f"{val:.2f}"))
    elif rounding_rule == 'exact':
        return amt.quantize(Decimal('0.01'))
    else:  # default 'nearest_one'
        val = round(float(amt))
        return Decimal(str(f"{val:.2f}"))


def get_total_working_days(month, year, lop_rule='working_days', weekend_rule='sunday_only', default_working_days=None):
    """Calculate total expected working days in the month according to the configured rule."""
    days_in_month = calendar.monthrange(year, month)[1]
    if lop_rule == 'calendar_days':
        return days_in_month
    elif lop_rule in ('fixed_30', 'fixed_days', 'fixed'):
        # Prefer HRMSSettings.default_working_days (e.g. 26) over hard-coded 30
        if default_working_days is not None and int(default_working_days) > 0:
            return int(default_working_days)
        return 30

    exclude_weekdays = {7}  # Sunday
    if weekend_rule == 'sat_sun' or lop_rule in ['working_days_5', 'exclude_sat_sun', '5_day_week']:
        exclude_weekdays = {6, 7}  # Saturday & Sunday

    working_days = 0
    for day in range(1, days_in_month + 1):
        if datetime.date(year, month, day).isoweekday() not in exclude_weekdays:
            working_days += 1
    return working_days or days_in_month


def get_attendance_breakdown(employee, month, year, total_working_days, hrms_settings=None):
    """
    Computes effective present days, paid leave days, absent days, and LOP days.
    Guarantees:
    1. Unlogged days between joining date and month-end default to present (no partial-log penalty).
    2. Mid-month joiners count pre-joining days as LOP while preserving post-joining absences.
    3. Unpaid leaves and quota-exhausted leaves are tracked as LOP, not paid days.
    4. Respects tenant weekend settings (Sunday only vs. Saturday & Sunday).
    """
    if hrms_settings is None and employee:
        hrms_settings = get_hrms_settings(employee.tenant)

    weekend_rule = getattr(hrms_settings, 'weekend_rule', 'sunday_only') if hrms_settings else 'sunday_only'
    lop_rule = getattr(hrms_settings, 'lop_calculation_rule', 'working_days') if hrms_settings else 'working_days'

    exclude_weekdays = {7}
    if weekend_rule == 'sat_sun' or lop_rule in ['working_days_5', 'exclude_sat_sun', '5_day_week']:
        exclude_weekdays = {6, 7}

    start_date = datetime.date(year, month, 1)
    days_in_month = calendar.monthrange(year, month)[1]
    end_date = datetime.date(year, month, days_in_month)

    doj = employee.date_of_joining if employee else None
    if isinstance(doj, str):
        try:
            doj = datetime.date.fromisoformat(doj)
        except (ValueError, TypeError):
            doj = start_date

    # Mid-month joining days before joining date
    days_before_joining = 0
    if doj and doj > start_date and doj <= end_date:
        for d in range(1, doj.day):
            if datetime.date(year, month, d).isoweekday() not in exclude_weekdays:
                days_before_joining += 1

    records = {
        r.date: r for r in AttendanceRecord.objects.filter(
            tenant=employee.tenant,
            employee=employee,
            date__range=(start_date, end_date)
        )
    }

    # Pre-fetch approved unpaid/LWP leave dates for accurate LOP detection
    approved_leaves = LeaveApplication.objects.filter(
        employee=employee,
        status='approved',
        start_date__lte=end_date,
        end_date__gte=start_date
    ).select_related('leave_type')

    unpaid_leave_dates = set()
    for app in approved_leaves:
        if not app.leave_type.is_paid or app.lwp_days > 0:
            cur = max(app.start_date, start_date)
            app_end = min(app.end_date, end_date)
            while cur <= app_end:
                if cur.isoweekday() not in exclude_weekdays:
                    unpaid_leave_dates.add(cur)
                cur += datetime.timedelta(days=1)

    absent_days = Decimal('0.0')
    paid_leave_days = Decimal('0.0')
    logged_lop_days = Decimal('0.0')
    actual_present = Decimal('0.0')
    absent_dates_list = []
    unpaid_leave_dates_list = []

    for d in range(1, days_in_month + 1):
        cur_date = datetime.date(year, month, d)
        if cur_date.isoweekday() in exclude_weekdays:
            continue  # Weekend

        # If before joining, it's counted in days_before_joining
        if doj and cur_date < doj:
            continue

        rec = records.get(cur_date)
        if rec:
            if rec.status == 'absent':
                absent_days += Decimal('1.0')
                logged_lop_days += Decimal('1.0')
                absent_dates_list.append(str(cur_date))
            elif rec.status == 'half_day':
                actual_present += Decimal('0.5')
                absent_days += Decimal('0.5')
                logged_lop_days += Decimal('0.5')
                absent_dates_list.append(f"{cur_date} (half-day)")
            elif rec.status == 'leave':
                if cur_date in unpaid_leave_dates:
                    logged_lop_days += Decimal('1.0')
                    unpaid_leave_dates_list.append(str(cur_date))
                else:
                    paid_leave_days += Decimal('1.0')
            elif rec.status == 'present':
                actual_present += Decimal('1.0')
        else:
            # Unlogged post-joining weekdays default to present (no partial-log penalty)
            actual_present += Decimal('1.0')

    total_lop = Decimal(str(days_before_joining)) + logged_lop_days
    # Payable days for salary proration (= working − LOP); includes paid leave, not labeled “present”
    payable_days = max(Decimal('0.0'), Decimal(str(total_working_days)) - total_lop)

    return {
        'present_days': actual_present,
        'payable_days': payable_days,
        'paid_leave_days': paid_leave_days,
        'absent_days': absent_days,
        'lop_days': total_lop,
        'days_before_joining': days_before_joining,
        'absent_dates': absent_dates_list,
        'unpaid_leave_dates': unpaid_leave_dates_list,
    }


def get_present_days(employee, month, year):
    """Backward-compatible helper returning payable days (working − LOP)."""
    hrms_settings = get_hrms_settings(employee.tenant) if employee else None
    lop_rule = getattr(hrms_settings, 'lop_calculation_rule', 'working_days') if hrms_settings else 'working_days'
    default_wd = getattr(hrms_settings, 'default_working_days', None) if hrms_settings else None
    total_working = get_total_working_days(
        month, year, lop_rule=lop_rule, default_working_days=default_wd
    )
    breakdown = get_attendance_breakdown(employee, month, year, total_working, hrms_settings)
    return breakdown.get('payable_days', breakdown['present_days'])


def compute_overtime(employee, month, year):
    """Gathers approved overtime hours and total payout for the month."""
    start_date = datetime.date(year, month, 1)
    end_date = datetime.date(year, month, calendar.monthrange(year, month)[1])

    overtimes = OvertimeRecord.objects.filter(
        tenant=employee.tenant,
        employee=employee,
        date__range=(start_date, end_date),
        status='approved'
    )

    total_hours = sum((o.hours for o in overtimes), Decimal('0.0'))
    total_amount = sum((o.amount for o in overtimes), Decimal('0.0'))

    return total_hours, total_amount


STATUTORY_PF_WAGE_CEILING = Decimal('15000.00')


def statutory_pf_wage_ceiling(on_date=None):
    """
    The statutory EPF/EPS wage ceiling in force on on_date. Single source for every PF cap.
    VERIFY / TODO (awaiting Cenvora's go-ahead): EPFO S.O. 5109(E) raised the ceiling from ₹15,000 to
    ₹25,000 w.e.f. 17-09-2026. A dated ceiling table (and the September split, and the s.2(88) wage
    base) will be added here without touching callers. For now this always returns ₹15,000.
    """
    return STATUTORY_PF_WAGE_CEILING


def pf_wage_ceiling(on_date=None, hrms_settings=None):
    """PF wage cap for on_date: the tenant's configured ceiling if set, else the statutory one."""
    configured = getattr(hrms_settings, 'pf_wage_ceiling', None) if hrms_settings is not None else None
    return Decimal(str(configured)) if configured else statutory_pf_wage_ceiling(on_date)


def compute_pf(basic_salary, hrms_settings=None, on_date=None):
    """
    Computes Employee PF and Employer PF contributions on the PF wage (Basic + DA).
    Wage ceiling from pf_wage_ceiling(on_date); EPS capped at 8.33% of the statutory ceiling.
    """
    basic = Decimal(str(basic_salary))
    # Default ON (statutory ceiling); tenant may opt out via HRMS settings
    apply_ceiling = True if hrms_settings is None else bool(hrms_settings.pf_apply_ceiling)
    if apply_ceiling:
        ceiling = pf_wage_ceiling(on_date, hrms_settings)
        pf_wage = min(basic, ceiling)
    else:
        pf_wage = basic

    emp_rate = Decimal(str(hrms_settings.pf_employee_rate if hrms_settings else 12.0)) / Decimal('100')
    empr_rate = Decimal(str(hrms_settings.pf_employer_rate if hrms_settings else 12.0)) / Decimal('100')

    emp_pf = (pf_wage * emp_rate).quantize(Decimal('0.01'))
    employer_pf = (pf_wage * empr_rate).quantize(Decimal('0.01'))

    # Statutory EPFO EPS Cap: 8.33% capped at ₹1,250 (which is 8.33% of ₹15,000 ceiling).
    # The remainder of the 12% employer contribution goes to EPF.
    eps_wage_ceiling = statutory_pf_wage_ceiling(on_date)
    eps_cap = Decimal('1250.00') if eps_wage_ceiling == STATUTORY_PF_WAGE_CEILING else \
        (eps_wage_ceiling * Decimal('0.0833')).quantize(Decimal('1'))
    eps_wage = min(pf_wage, eps_wage_ceiling)
    if eps_wage >= eps_wage_ceiling:
        employer_eps = eps_cap
    else:
        employer_eps = min(Decimal(str(round(float(eps_wage) * (8.33 / 100.0), 2))), eps_cap)
    employer_epf = max(Decimal('0.00'), employer_pf - employer_eps)

    return {
        'employee_pf': emp_pf,
        'employer_pf': employer_pf,
        'employer_epf': employer_epf,
        'employer_eps': employer_eps,
        # Contribution base: the PF wage after the ceiling (what the 12% is applied to).
        'pf_contribution_base': pf_wage.quantize(Decimal('0.01')),
    }


PF_WAGES_META_KEY = '_pf_wages'


def custom_pf_wage_names(assignment):
    """Employee-level custom allowances flagged 'Counts as PF wages' (stored on the assignment)."""
    names = (getattr(assignment, 'computed_components', None) or {}).get(PF_WAGES_META_KEY) or []
    return {str(n) for n in names} if isinstance(names, (list, tuple)) else set()


def pf_wage_component_names(assignment):
    """Names counted in PF wages besides Basic: structure components flagged counts_as_pf_wages, plus
    custom allowances (names that are NOT structure components) flagged on the assignment. A key that IS a
    structure component name is that component's amount, so only the structure flag applies to it."""
    structure = {c.name: c for c in assignment.salary_structure.components.all()}
    names = {n for n, c in structure.items() if c.counts_as_pf_wages and not c.is_basic}
    names |= {n for n in custom_pf_wage_names(assignment) if n not in structure}
    return names


def _inr(v):
    v = Decimal(str(v)).quantize(Decimal('0.01'))
    return f"{v:,.0f}" if v == v.to_integral_value() else f"{v:,.2f}"


def compute_esi(gross_salary, hrms_settings=None):
    """
    Computes Employee and Employer ESI.
    Applies only if gross monthly salary is <= ₹21,000 (statutory threshold).
    Under Rule 52 of ESI (Central) Rules, 1950, all fractions of a rupee are rounded off
    to the next higher rupee (ROUND_CEILING).
    """
    from decimal import ROUND_CEILING

    gross = Decimal(str(gross_salary))
    ceiling = Decimal(str(hrms_settings.esi_wage_ceiling if hrms_settings else 21000.0))

    if gross <= ceiling:
        emp_rate = Decimal(str(hrms_settings.esi_employee_rate if hrms_settings else 0.75)) / Decimal('100')
        empr_rate = Decimal(str(hrms_settings.esi_employer_rate if hrms_settings else 3.25)) / Decimal('100')
        emp_esi = (gross * emp_rate).quantize(Decimal('1'), rounding=ROUND_CEILING).quantize(Decimal('0.01'))
        employer_esi = (gross * empr_rate).quantize(Decimal('1'), rounding=ROUND_CEILING).quantize(Decimal('0.01'))
    else:
        emp_esi = Decimal('0.00')
        employer_esi = Decimal('0.00')

    return {
        'employee_esi': emp_esi,
        'employer_esi': employer_esi
    }


def compute_tds(gross_salary, regime='new', month=None, year=None):
    """
    Legacy helper: levelized monthly TDS from annual projection.
    Prefer compute_dynamic_tds for real payslips.
    """
    import datetime
    today = datetime.date.today()
    month = int(month or today.month)
    year = int(year or today.year)
    annual_gross = Decimal(str(gross_salary)) * Decimal('12')
    std_ded = Decimal('75000.00') if regime == 'new' else Decimal('50000.00')
    taxable_income = max(Decimal('0.00'), annual_gross - std_ded)
    _, _, _, _, total_annual_tax = compute_tax_on_income(
        taxable_income, regime=regime, month=month, year=year
    )
    monthly_tax = total_annual_tax / Decimal('12')
    return monthly_tax.quantize(Decimal('0.01'))


def _normalize_pt_state_name(work_state):
    """Map KA / 29 / Karnataka → full state name used by ProfessionalTaxSlab rows."""
    state = (work_state or '').strip()
    if not state:
        return ''
    try:
        from billing.gst_utils import CODE_TO_STATE_NAME, normalize_state_code
        code = normalize_state_code(state)
        if code and code in CODE_TO_STATE_NAME:
            return CODE_TO_STATE_NAME[code]
    except Exception:
        pass
    return state


def compute_pt(gross_salary, work_state, month=None, on_date=None, employee=None, tenant=None, hrms_settings=None):
    """
    State-wise Professional Tax using date-versioned ProfessionalTaxSlab rows.

    - gross_salary must be the month's ACTUAL gross (after LOP proration).
    - The February amount is configurable per slab via ``february_amount``
      (Karnataka FY26-27: ₹200/mo, ₹300 in Feb for gross >= ₹25,000; signed off by Rudra CA).
    - Employees flagged ``pt_exempt_disability`` (40%+) or ``pt_exempt_armed_forces`` pay nil.
    Accepts full name, GST state code (29), or abbreviation (KA).
    Empty work_state falls back to tenant/company state via resolve_work_state.
    """
    import datetime
    from hr.services.work_state import resolve_work_state

    if employee is not None and (
        getattr(employee, 'pt_exempt_disability', False)
        or getattr(employee, 'pt_exempt_armed_forces', False)
    ):
        return Decimal('0.00')

    tenant_obj = tenant or (getattr(employee, 'tenant', None) if employee else None)
    settings_obj = hrms_settings
    if settings_obj is None and tenant_obj is not None:
        try:
            settings_obj = getattr(tenant_obj, 'hrms_settings', None)
        except Exception:
            settings_obj = None
    if settings_obj is not None and getattr(settings_obj, 'pt_enabled', True) is False:
        return Decimal('0.00')

    gross = Decimal(str(gross_salary))
    state = resolve_work_state(employee=employee, tenant=tenant, work_state=work_state)
    if not state:
        state = _normalize_pt_state_name(work_state)
    if not state:
        return Decimal('0.00')

    as_of = on_date or datetime.date.today()
    month = int(month or as_of.month)

    qs = ProfessionalTaxSlab.objects.filter(
        state_name__iexact=state,
    ).filter(
        Q(lower_exclusive=False, lower_bound__lte=gross) | Q(lower_exclusive=True, lower_bound__lt=gross)
    ).filter(
        Q(upper_bound__isnull=True) | Q(upper_bound__gte=gross)
    ).filter(
        Q(effective_from__isnull=True) | Q(effective_from__lte=as_of)
    ).filter(
        Q(effective_to__isnull=True) | Q(effective_to__gte=as_of)
    ).order_by('-effective_from', '-lower_bound')

    slab = qs.first()
    if not slab:
        return Decimal('0.00')

    amount = Decimal(str(slab.pt_amount))
    special_month = getattr(slab, 'special_month', None) or 2
    if month == special_month and slab.february_amount is not None and amount > 0:
        return Decimal(str(slab.february_amount)).quantize(Decimal('0.01'))
    return amount.quantize(Decimal('0.01'))


def compute_pt_arrears(employee, related_month, related_year, paid_gross, revised_gross, tenant=None):
    """
    UAT P1 #1 (Rudra CA): PT on arrears is slabbed against the month the arrears RELATE to,
    not the month they are paid. Returns the extra PT due for that month:
        PT(revised gross, slab of related month) − PT(gross already paid, same slab).
    """
    import calendar as _cal
    day = min(28, _cal.monthrange(int(related_year), int(related_month))[1])
    on = datetime.date(int(related_year), int(related_month), day)
    kw = dict(month=int(related_month), on_date=on, employee=employee, tenant=tenant)
    before = compute_pt(paid_gross, '', **kw)
    after = compute_pt(revised_gross, '', **kw)
    return (after - before).quantize(Decimal('0.01'))


SPECIAL_ALLOWANCE = 'Special Allowance'


VERIFY_SALARY_STRUCTURE = 'VERIFY salary structure'


def _component_snapshot(computed_components):
    return {k: str(v) for k, v in (computed_components or {}).items() if not str(k).startswith('_')}


def scaling_confirmed(assignment):
    """True if an admin confirmed scaling for exactly this CTC and these components."""
    c = getattr(assignment, 'ctc_scaling_confirmation', None)
    if not c:
        return False
    return (Decimal(str(c.get('monthly_ctc', '0'))) == Decimal(str(assignment.monthly_ctc or 0))
            and c.get('components') == _component_snapshot(assignment.computed_components))


def scale_to_ctc(earnings, ctc):
    """Pro-rata scale of earnings to CTC (paise drift goes to the largest component)."""
    D = Decimal
    others = sum(earnings.values(), D('0'))
    if others <= 0:
        return dict(earnings)
    factor = ctc / others
    out = {k: (v * factor).quantize(D('0.01')) for k, v in earnings.items()}
    drift = ctc - sum(out.values(), D('0'))
    if drift and out:
        k = max(out, key=lambda n: out[n])
        out[k] += drift
    return out


def balance_earnings_to_ctc(full_earnings, monthly_ctc, allow_scaling=False):
    """
    Un-prorated monthly earnings balanced so gross == monthly CTC (Rudra CA):
      - below CTC: the shortfall goes to Special Allowance;
      - above CTC: Special Allowance is reduced, floored at 0;
      - if the other components alone still exceed CTC there is NO silent scaling: unless an admin
        has confirmed scaling (allow_scaling), the stored components are used as they are (gross > CTC)
        and a 'VERIFY salary structure' note is returned, which blocks approval of the run.
        With allow_scaling, all earnings are scaled pro rata to CTC.
    Cenvora's CTC excludes employer PF/ESI (they sit on top as total employer cost), so nothing is
    subtracted for them. A CTC of 0 (not set) leaves the components as they are.
    Returns (earnings_dict, gross, notes).
    """
    D = Decimal
    earnings = {k: D(str(v)) for k, v in (full_earnings or {}).items()}
    ctc = D(str(monthly_ctc or 0))
    notes = []
    total = sum(earnings.values(), D('0'))
    if ctc <= 0:
        return earnings, total, notes
    if total < ctc:
        earnings[SPECIAL_ALLOWANCE] = earnings.get(SPECIAL_ALLOWANCE, D('0')) + (ctc - total)
    elif total > ctc:
        excess = total - ctc
        sa = earnings.get(SPECIAL_ALLOWANCE)
        if sa is not None:
            cut = min(sa, excess)
            earnings[SPECIAL_ALLOWANCE] = sa - cut
            excess -= cut
        if excess > 0:
            if allow_scaling:
                earnings = scale_to_ctc(earnings, ctc)
                notes.append('Salary components exceed monthly CTC; scaled to CTC as confirmed by admin')
            else:
                notes.append(f'{VERIFY_SALARY_STRUCTURE}: components exceed monthly CTC by ₹{excess:.2f}')
    gross = sum(earnings.values(), D('0'))
    return earnings, gross, notes


def compute_gross(employee, month, year):
    """
    Computes prorated gross salary, differentiating earning components from deduction components.
    Ensures that components defined with type='earning' form the gross salary,
    while type='deduction' components are categorized as deductions.
    """
    start_date = datetime.date(year, month, 1)
    end_date = datetime.date(year, month, calendar.monthrange(year, month)[1])

    assignment = EmployeeSalaryAssignment.objects.filter(
        tenant=employee.tenant,
        employee=employee,
        effective_from__lte=end_date
    ).order_by(*LATEST_ASSIGNMENT_ORDER).first()

    if not assignment:
        return Decimal('0.0'), None, Decimal('0.0'), {}, {}

    settings = get_hrms_settings(employee.tenant)
    working_days = Decimal(str(get_total_working_days(
        month, year, settings.lop_calculation_rule,
        weekend_rule=getattr(settings, 'weekend_rule', 'sunday_only'),
        default_working_days=getattr(settings, 'default_working_days', None),
    )))

    if working_days == Decimal('0.0'):
        return Decimal('0.0'), assignment, Decimal('0.0'), {}, {}

    breakdown = get_attendance_breakdown(employee, month, year, int(working_days), settings)
    payable_days = breakdown.get('payable_days', breakdown['present_days'])

    proration_factor = payable_days / working_days

    # Separate earnings from deductions based on SalaryStructure component types
    structure_components = {c.name: c for c in assignment.salary_structure.components.all()}
    
    full_earnings = {}
    custom_deductions_map = {}

    for comp_name, value_str in assignment.computed_components.items():
        if str(comp_name).startswith('_'):
            continue  # metadata (e.g. _basic_pct) — not an earning
        comp_obj = structure_components.get(comp_name)
        comp_type = comp_obj.type if comp_obj else 'earning'
        try:
            val = Decimal(str(value_str))
        except Exception:
            continue

        if comp_type == 'deduction':
            # Custom deduction defined in salary structure (e.g. Canteen, Transport)
            prorated_val = (val * proration_factor).quantize(Decimal('0.01'))
            custom_deductions_map[comp_name] = prorated_val
        else:
            full_earnings[comp_name] = val

    # Rudra CA: monthly gross = monthly CTC (employer PF/ESI are not part of Cenvora's CTC) and
    # never above it. Special Allowance balances in both directions, floored at 0.
    confirmed = scaling_confirmed(assignment)
    full_earnings, total_monthly_gross, _gross_notes = balance_earnings_to_ctc(
        full_earnings, assignment.monthly_ctc, allow_scaling=confirmed)
    # Passed to compute_payslip_for_employee (flag + scaled preview for the admin to confirm).
    assignment._ctc_notes = _gross_notes
    assignment._ctc_scaled_preview = None
    if any(n.startswith(VERIFY_SALARY_STRUCTURE) for n in _gross_notes):
        assignment._ctc_scaled_preview = {k: str(v) for k, v in scale_to_ctc(
            full_earnings, Decimal(str(assignment.monthly_ctc))).items()}
    earnings_map = {k: (v * proration_factor).quantize(Decimal('0.01')) for k, v in full_earnings.items()}

    prorated_gross = (total_monthly_gross * proration_factor).quantize(Decimal('0.01'))

    return prorated_gross, assignment, proration_factor, earnings_map, custom_deductions_map


def compute_advances_and_loans(employee, gross_available, allow_negative=False):
    """
    Calculates monthly installment recovery for active advances and loans.
    Deduction is strictly capped at the outstanding balance.
    Returns: advance_deduction, loan_deduction, recovery_details list
    """
    active_loans = EmployeeAdvanceLoan.objects.filter(
        tenant=employee.tenant,
        employee=employee,
        status='active',
        outstanding_balance__gt=0
    ).order_by('disbursement_date')

    advance_deduction = Decimal('0.00')
    loan_deduction = Decimal('0.00')
    available = Decimal(str(gross_available))
    recovery_details = []

    for loan in active_loans:
        if not allow_negative and available <= 0:
            break

        installment = min(Decimal(str(loan.monthly_installment)), Decimal(str(loan.outstanding_balance)))
        if not allow_negative:
            installment = min(installment, available)

        if loan.record_type == 'advance':
            advance_deduction += installment
        else:
            loan_deduction += installment

        available -= installment
        recovery_details.append({
            'loan_id': str(loan.id),
            'record_type': loan.record_type,
            'installment': installment,
            'remaining_after': loan.outstanding_balance - installment,
            'reason': f"{loan.get_record_type_display()} EMI recovery (Balance after: ₹{loan.outstanding_balance - installment})"
        })

    return advance_deduction, loan_deduction, recovery_details


def compute_payslip_for_employee(employee, payroll_run):
    """
    Computes a complete, transparent payslip for an employee within a payroll run.
    Stores itemized earnings, deductions, and user-facing deduction reasons.
    """
    month = payroll_run.month
    year = payroll_run.year
    tenant = payroll_run.tenant
    settings = get_hrms_settings(tenant)

    if employee.employment_type == 'contract':
        return None

    working_days = get_total_working_days(
        month, year, settings.lop_calculation_rule,
        weekend_rule=getattr(settings, 'weekend_rule', 'sunday_only'),
        default_working_days=getattr(settings, 'default_working_days', None),
    )
    breakdown = get_attendance_breakdown(employee, month, year, working_days, settings)

    prorated_gross, assignment, proration_factor, earnings_map, custom_deductions = compute_gross(employee, month, year)

    if not assignment:
        return None

    # Overtime
    ot_hours, ot_amount = compute_overtime(employee, month, year)

    # Allowances and Bonuses for this month/year (or recurring)
    allowances_bonuses = EmployeeAllowanceBonus.objects.filter(
        tenant=employee.tenant,
        employee=employee,
        status='approved'
    ).filter(
        Q(is_recurring=True) | Q(effective_date__year=year, effective_date__month=month)
    )
    
    total_ab_amount = Decimal('0.00')
    ab_breakdown = []
    for ab in allowances_bonuses:
        if getattr(ab, 'calculation_mode', 'fixed') == 'per_day':
            days_count = Decimal(str(breakdown['present_days']))
            calc_amt = (Decimal(str(ab.amount)) * days_count).quantize(Decimal('0.01'))
            label = f"{ab.get_record_type_display()}: {ab.title} (₹{ab.amount}/day × {days_count} days)"
        else:
            calc_amt = Decimal(str(ab.amount)).quantize(Decimal('0.01'))
            label = f"{ab.get_record_type_display()}: {ab.title}"
        total_ab_amount += calc_amt
        ab_breakdown.append((label, calc_amt))

    # UAT P1 #10: DOJ-correction arrears (+) / same-FY recovery (−) for months already run;
    # earlier-FY recovery is a post-tax deduction (Rudra CA).
    from hr.services.doj_correction import pending_for_payslip, carry_excess_recovery
    doj = pending_for_payslip(employee, month, year, settings)
    doj_earn_total = Decimal('0.00')
    for label, amt in doj['earning_lines']:
        total_ab_amount += amt
        doj_earn_total += amt
        ab_breakdown.append((label, amt))

    gross_with_earnings = (prorated_gross + ot_amount + total_ab_amount).quantize(Decimal('0.01'))
    if doj['corrections']:
        # Taxable gross is floored at 0; the unrecovered excess carries into the next run.
        excess = -gross_with_earnings if gross_with_earnings < 0 else Decimal('0.00')
        if excess > 0:
            gross_with_earnings = Decimal('0.00')
            doj_earn_total += excess
            ab_breakdown.append((f'DOJ correction recovery carried to next run', excess))
        carry_excess_recovery(doj['corrections'], excess, int(month), int(year))

    # Basic component lookup for PF — same fallback as salary card (50% CTC / computed Basic)
    # PF wage = Basic actually paid this month (the scaled Basic after a confirmed CTC scaling),
    # prorated, plus DA below; compute_pf applies pf_wage_ceiling().
    # VERIFY (Rudra review item, not built): Code on Wages s.2(y) 50% add-back — if excluded allowances
    # exceed 50% of total remuneration, the excess is added back to wages for PF/ESI.
    basic_comp = assignment.salary_structure.components.filter(is_basic=True).first()
    if basic_comp and basic_comp.name in earnings_map:
        basic_salary = Decimal(str(earnings_map[basic_comp.name])).quantize(Decimal('0.01'))
    elif basic_comp:
        base_basic_str = assignment.computed_components.get(basic_comp.name, '0.0')
        basic_salary = (Decimal(str(base_basic_str)) * proration_factor).quantize(Decimal('0.01'))
    else:
        comps = assignment.computed_components or {}
        raw_basic = comps.get('Basic') or comps.get('basic')
        if raw_basic is not None and str(raw_basic).strip() != '':
            base_basic = Decimal(str(raw_basic))
        else:
            base_basic = (Decimal(str(assignment.monthly_ctc or 0)) * Decimal('0.50')).quantize(Decimal('0.01'))
        basic_salary = (base_basic * proration_factor).quantize(Decimal('0.01'))

    # EPF Act s.6: PF wages = Basic + DA / retaining allowance (components flagged counts_as_pf_wages), as paid.
    da_salary = Decimal('0.00')
    for name in pf_wage_component_names(assignment):
        if name in earnings_map:
            da_salary += Decimal(str(earnings_map[name]))
    da_salary = da_salary.quantize(Decimal('0.01'))
    pf_wage_paid = (basic_salary + da_salary).quantize(Decimal('0.01'))

    # Statutory Calculations
    _month_end = datetime.date(int(year), int(month), calendar.monthrange(int(year), int(month))[1])
    pf_details = compute_pf(pf_wage_paid, settings, on_date=_month_end)
    arrear_pf = doj['pf']
    if arrear_pf['wages'] > 0:
        pf_details = dict(pf_details)
        for k in ('employee_pf', 'employer_pf', 'employer_epf', 'employer_eps'):
            pf_details[k] = (Decimal(str(pf_details[k])) + arrear_pf[k]).quantize(Decimal('0.01'))
    esi_details = compute_esi(gross_with_earnings, settings)
    # UAT P1 item 9: company-level PF / ESI coverage (both default on) and per-employee PF membership.
    if (settings is not None and not getattr(settings, 'pf_enabled', True)) or getattr(employee, 'pf_member', None) is False:
        pf_details = {k: (Decimal('0.00') if isinstance(v, Decimal) else v) for k, v in pf_details.items()}
    if settings is not None and not getattr(settings, 'esi_enabled', True):
        esi_details = {k: (Decimal('0.00') if isinstance(v, Decimal) else v) for k, v in esi_details.items()}
    tds_data = compute_dynamic_tds(employee, gross_with_earnings, month, year)
    tds_val = tds_data['monthly_tds']
    import datetime as _dt
    import calendar as _cal
    pt_day = min(28, _cal.monthrange(int(year), int(month))[1])
    from hr.services.work_state import resolve_work_state
    resolved_pt_state = resolve_work_state(employee=employee, tenant=tenant)
    pt_val = compute_pt(
        max(Decimal('0.00'), gross_with_earnings - doj_earn_total),  # arrears are slabbed by their own month
        resolved_pt_state,
        month=int(month),
        on_date=_dt.date(int(year), int(month), pt_day),
        employee=employee,
        tenant=tenant,
        hrms_settings=settings,
    )

    pt_val = (pt_val + doj['pt_arrears']).quantize(Decimal('0.01'))

    # Custom deductions total
    custom_deductions_total = sum(custom_deductions.values(), Decimal('0.00'))
    doj_post_tax = sum((a for _l, a in doj['deduction_lines']), Decimal('0.00'))

    # Statutory Deductions subtotal
    statutory_deductions = (
        pf_details['employee_pf'] +
        esi_details['employee_esi'] +
        tds_val +
        pt_val +
        custom_deductions_total
    )

    available_for_loans = max(Decimal('0.00'), gross_with_earnings - statutory_deductions)
    advance_rec, loan_rec, loan_recovery_details = compute_advances_and_loans(
        employee, available_for_loans, settings.allow_negative_salary
    )

    # Earlier-FY DOJ recovery = min(balance, cap% x wages - other deductions, net before recovery), >= 0.
    # Default cap 50% of wages on TOTAL deductions (Code on Wages s.18). VERIFY limit/applicability,
    # and which deductions count toward the 50%.
    from hr.services.doj_correction import cap_prior_fy_recovery, carry_prior_fy_recovery
    doj_recovery_balance = Decimal('0.00')
    if doj['corrections']:
        doj['deduction_lines'], doj_post_tax, doj_recovery_balance = cap_prior_fy_recovery(
            doj['deduction_lines'], gross_with_earnings,
            gross_with_earnings - statutory_deductions - advance_rec - loan_rec,
            getattr(settings, 'doj_recovery_cap_percent', None),
            other_deductions=statutory_deductions + advance_rec + loan_rec)
        rm, ry = doj.get('prior_fy_month', (int(month), int(year)))
        carry_prior_fy_recovery(doj['corrections'], doj_recovery_balance, int(month), int(year), rm, ry)
    raw_total_deductions = (statutory_deductions + advance_rec + loan_rec + doj_post_tax).quantize(Decimal('0.01'))
    raw_net_salary = (gross_with_earnings - raw_total_deductions).quantize(Decimal('0.01'))

    # Apply tenant salary rounding rule
    rounding_rule = settings.salary_rounding or 'nearest_one'
    net_salary = apply_rounding(raw_net_salary, rounding_rule)
    total_deductions = (gross_with_earnings - net_salary).quantize(Decimal('0.01'))

    # Employer Contributions
    employer_total = (pf_details['employer_pf'] + esi_details['employer_esi']).quantize(Decimal('0.01'))

    # Itemized Breakdown
    earnings = {}
    for cname, cval in earnings_map.items():
        earnings[cname] = str(cval)

    if ot_amount > 0:
        earnings['Overtime'] = str(ot_amount)

    for key_label, calc_amt in ab_breakdown:
        earnings[key_label] = str(calc_amt)

    deductions = {}
    deduction_reasons = {}
    ctc_notes = getattr(assignment, '_ctc_notes', None) or []
    if any(n.startswith(VERIFY_SALARY_STRUCTURE) for n in ctc_notes):
        deduction_reasons[VERIFY_SALARY_STRUCTURE] = {
            'amount': '0', 'reason': ' '.join(ctc_notes), 'warnings': ctc_notes,
            'monthly_ctc': str(assignment.monthly_ctc), 'assignment_id': str(assignment.pk),
            'stored_components': _component_snapshot(assignment.computed_components),
            'scaled_components': getattr(assignment, '_ctc_scaled_preview', None),
        }

    # 1. Loss of Pay (LOP) Reason
    if breakdown['lop_days'] > 0:
        lop_reasons = []
        if breakdown['days_before_joining'] > 0:
            lop_reasons.append(f"{breakdown['days_before_joining']} day(s) before joining ({employee.date_of_joining})")
        if breakdown['absent_dates']:
            lop_reasons.append(f"Absences on: {', '.join(breakdown['absent_dates'][:4])}")
        if breakdown['unpaid_leave_dates']:
            lop_reasons.append(f"Unpaid leave on: {', '.join(breakdown['unpaid_leave_dates'][:4])}")
        
        payable = breakdown.get('payable_days', breakdown['present_days'])
        reason_text = (
            f"Prorated salary based on {payable} payable days "
            f"({breakdown['present_days']} present + {breakdown['paid_leave_days']} paid leave) "
            f"of {working_days} working days. "
        ) + "; ".join(lop_reasons)
        deduction_reasons['Loss of Pay (LOP)'] = {
            'days': str(breakdown['lop_days']),
            'reason': reason_text
        }

    # 2. Provident Fund (PF)
    if pf_details['employee_pf'] > 0:
        _pf_base = Decimal(str(pf_details.get('pf_contribution_base') or pf_wage_paid)).quantize(Decimal('0.01'))
        deductions['PF'] = str(pf_details['employee_pf'])
        deduction_reasons['PF'] = {
            'amount': str(pf_details['employee_pf']),
            'reason': (f"Employee statutory 12% contribution on PF wage ₹{_inr(pf_wage_paid)}"
                       + (f" (capped at ₹{_inr(_pf_base)})" if _pf_base < pf_wage_paid else '')
                       + f" (Basic ₹{_inr(basic_salary)}" + (f" + DA/RA ₹{_inr(da_salary)}" if da_salary else '') + ")"),
            # pf_wage = statutory PF wage (Basic + DA/RA, uncapped); pf_contribution_base = after the ceiling.
            'pf_wage': str(pf_wage_paid), 'pf_contribution_base': str(_pf_base),
            'basic': str(basic_salary), 'da': str(da_salary),
        }

    # 3. Employee State Insurance (ESI)
    if esi_details['employee_esi'] > 0:
        deductions['ESI'] = str(esi_details['employee_esi'])
        deduction_reasons['ESI'] = {
            'amount': str(esi_details['employee_esi']),
            'reason': f"Employee statutory 0.75% contribution on gross ₹{gross_with_earnings} (≤ ₹21,000 threshold)"
        }

    # 4. Tax Deducted at Source (TDS under Section 192)
    if tds_val > 0:
        deductions['TDS'] = str(tds_val)
        deduction_reasons['TDS'] = {
            'amount': str(tds_val),
            'reason': tds_data['reason']
        }

    # 5. Professional Tax (PT)
    if pt_val > 0:
        deductions['PT'] = str(pt_val)
        deduction_reasons['PT'] = {
            'amount': str(pt_val),
            'reason': f"State statutory Professional Tax slab deduction for {resolved_pt_state or 'registered state'}"
        }

    # LOP docked amount = monthly CTC × lop_days / working_days (same denominator as proration)
    lop_days_dec = Decimal(str(breakdown.get('lop_days') or 0))
    working_days_dec = Decimal(str(working_days or 0))
    monthly_ctc_base = Decimal(str(assignment.monthly_ctc or 0))
    lop_amount = Decimal('0.00')
    if lop_days_dec > 0 and working_days_dec > 0 and monthly_ctc_base > 0:
        lop_amount = (monthly_ctc_base * lop_days_dec / working_days_dec).quantize(Decimal('0.01'))
        deduction_reasons['Loss of Pay (LOP)'] = {
            'amount': str(lop_amount),
            'reason': (
                f"{lop_days_dec} day(s) LOP docked from monthly CTC ₹{monthly_ctc_base} "
                f"over {int(working_days_dec)} working days"
            ),
        }

    # 6. Custom Structure Deductions
    for cname, cval in custom_deductions.items():
        deductions[cname] = str(cval)
        deduction_reasons[cname] = {
            'amount': str(cval),
            'reason': f"Recurring salary deduction component defined in {assignment.salary_structure.name}"
        }

    # 7. Salary Advance Recovery
    if advance_rec > 0:
        deductions['Salary Advance Recovery'] = str(advance_rec)
        adv_details = [d['reason'] for d in loan_recovery_details if d['record_type'] == 'advance']
        deduction_reasons['Salary Advance Recovery'] = {
            'amount': str(advance_rec),
            'reason': "; ".join(adv_details) or "Monthly salary advance recovery installment"
        }

    # 8. Loan Recovery
    if loan_rec > 0:
        deductions['Loan Recovery'] = str(loan_rec)
        ln_details = [d['reason'] for d in loan_recovery_details if d['record_type'] == 'loan']
        deduction_reasons['Loan Recovery'] = {
            'amount': str(loan_rec),
            'reason': "; ".join(ln_details) or "Monthly personal loan recovery installment"
        }

    # UAT P1 #10: DOJ correction post-tax recovery, PF arrears and review flags
    for label, amt in doj['deduction_lines']:
        deductions[label] = str(amt)
        deduction_reasons[label] = {'amount': str(amt), 'reason': (
            'Recovery of salary paid in an earlier financial year after a DOJ correction; '
            'deducted after tax (not a negative earning).')}
    if arrear_pf['wages'] > 0:
        deduction_reasons['PF (arrears)'] = {'amount': str(arrear_pf['employee_pf']), 'reason': (
            f"Employee PF on DOJ-correction arrears: PF wage ₹{arrear_pf['wages']} (basic + DA), capped at the "
            f"ceiling of the months the arrears relate to. Report in the ECR arrears columns.")}
    if doj_recovery_balance > 0:
        doj['warnings'].append(f'Earlier-FY recovery balance ₹{doj_recovery_balance} carried to the next payroll '
                               f'(total deductions capped at {getattr(settings, "doj_recovery_cap_percent", 50)}% of wages).')
    if doj['warnings']:
        deduction_reasons['DOJ correction'] = {'amount': '0', 'reason': ' '.join(doj['warnings']),
                                               'warnings': doj['warnings'],
                                               'lines': doj.get('breakdown', [])}

    payslip = Payslip(
        tenant=tenant,
        payroll_run=payroll_run,
        employee=employee,
        present_days=breakdown['present_days'],
        total_working_days=working_days,
        absent_days=breakdown['absent_days'],
        paid_leave_days=breakdown['paid_leave_days'],
        lop_days=breakdown['lop_days'],
        overtime_hours=ot_hours,
        overtime_amount=ot_amount,
        gross_salary=gross_with_earnings,
        earnings=earnings,
        deductions=deductions,
        deduction_reasons=deduction_reasons,
        employee_pf=pf_details['employee_pf'],
        employee_esi=esi_details['employee_esi'],
        tds=tds_val,
        professional_tax=pt_val,
        advance_recovery=advance_rec,
        loan_recovery=loan_rec,
        total_deductions=total_deductions,
        employer_pf=pf_details['employer_pf'],
        employer_epf=pf_details['employer_epf'],
        employer_eps=pf_details['employer_eps'],
        employer_esi=esi_details['employer_esi'],
        employer_total_contribution=employer_total,
        net_salary=net_salary,
        arrear_pf_wages=arrear_pf['wages'],
        arrear_employee_pf=arrear_pf['employee_pf'],
        arrear_employer_epf=arrear_pf['employer_epf'],
        arrear_employer_eps=arrear_pf['employer_eps'],
        doj_recovery_balance=doj_recovery_balance,
    )
    return payslip


def eligible_employees(run):
    """Joined on or before month-end; active/probation/notice, or logged attendance in the month."""
    days_in_month = calendar.monthrange(run.year, run.month)[1]
    start_date = datetime.date(run.year, run.month, 1)
    end_date = datetime.date(run.year, run.month, days_in_month)
    return Employee.objects.filter(
        tenant=run.tenant, date_of_joining__lte=end_date,
    ).exclude(employment_type='contract').filter(
        Q(status__in=['active', 'probation', 'notice_period']) |
        Q(attendance_records__date__range=(start_date, end_date))
    ).distinct()


class _Rollback(Exception):
    pass


ESI_GROSS_LIMIT = Decimal('21000')


def _payslip_pf_wage(ps, settings=None):
    """(PF contribution base, source) of a payslip, for the recalculation PREVIEW only.

    'stored': deduction_reasons['PF']['pf_contribution_base'] (payslips from #234 on).
    'derived': older payslips. Worked out from STATUTORY employee PF only: Payslip.employee_pf minus
    arrear_employee_pf (DOJ arrears PF is added into employee_pf). Cenvora has no VPF / voluntary or
    higher-wage PF field: employee_pf is the statutory contribution and any 'VPF' set up as a custom
    deduction lives in deductions, not employee_pf. The derived base is still capped at the ceiling
    helper's value in case such an extra was ever folded in.

    NEVER use a derived base as the source for a revised ECR or any PF difference calculation:
    recompute from the stored components (computed_components + compute_pf) instead.
    """
    pf = (ps.deduction_reasons or {}).get('PF') or {}
    if pf.get('pf_contribution_base') is not None:
        return Decimal(str(pf['pf_contribution_base'])), 'stored'
    statutory_ee = Decimal(str(ps.employee_pf or 0)) - Decimal(str(getattr(ps, 'arrear_employee_pf', 0) or 0))
    if statutory_ee <= 0:
        return Decimal('0.00'), 'derived'
    rate = Decimal(str(getattr(settings, 'pf_employee_rate', 12.0) if settings is not None else 12.0)) / Decimal('100')
    base = (statutory_ee / rate).quantize(Decimal('0.01'))
    if settings is None or bool(getattr(settings, 'pf_apply_ceiling', True)):
        run = ps.payroll_run
        on = datetime.date(int(run.year), int(run.month), calendar.monthrange(int(run.year), int(run.month))[1])
        base = min(base, pf_wage_ceiling(on, settings))
    return base, 'derived'


def preview_recalculation(run):
    """
    Dry run: compute every payslip the run would get, compare with the stored payslips, and roll
    everything back (nothing is saved). Returns per-employee old vs new gross, ESI and PT.
    """
    old = {ps.employee_id: ps for ps in Payslip.objects.filter(payroll_run=run).select_related('employee', 'payroll_run')}
    _settings = get_hrms_settings(run.tenant)
    rows = []
    try:
        with transaction.atomic():
            for emp in eligible_employees(run):
                ps = compute_payslip_for_employee(emp, run)
                if ps is None:
                    continue
                o = old.get(emp.pk)
                og = o.gross_salary if o else None
                ng = ps.gross_salary
                o_esi = (o.employee_esi or 0) > 0 if o else None
                n_esi = (ps.employee_esi or 0) > 0
                o_pt = o.professional_tax if o else None
                n_pt = ps.professional_tax
                esi_change = None
                if o is not None and o_esi != n_esi:
                    esi_change = 'now ESI-covered' if n_esi else 'no longer ESI-covered'
                verify = (ps.deduction_reasons or {}).get(VERIFY_SALARY_STRUCTURE)
                o_pfw, o_src = _payslip_pf_wage(o, _settings) if o else (None, None)
                n_pfw, _ = _payslip_pf_wage(ps, _settings)
                rows.append({
                    'employee_id': str(emp.pk), 'employee_code': emp.employee_code, 'name': emp.full_name,
                    'old_gross': str(og) if og is not None else None, 'new_gross': str(ng),
                    'gross_changed': og is None or og != ng,
                    'new_gross_within_esi_limit': ng <= ESI_GROSS_LIMIT,
                    'old_employee_esi': str(o.employee_esi) if o else None, 'new_employee_esi': str(ps.employee_esi),
                    'esi_change': esi_change,
                    'old_pt': str(o_pt) if o_pt is not None else None, 'new_pt': str(n_pt),
                    'pt_changed': o is not None and o_pt != n_pt,
                    'old_pf_wage': str(o_pfw) if o_pfw is not None else None,
                    'pf_base_source': o_src,  # 'derived' = display/compare only, never an ECR source
                    'new_pf_wage': str(n_pfw) if n_pfw is not None else None,
                    # Only the contribution base or the PF amount, not an internal representation.
                    'pf_wage_changed': o is not None and (o_pfw != n_pfw
                                                          or (o.employee_pf or 0) != (ps.employee_pf or 0)),
                    'verify_salary_structure': bool(verify),
                    'verify_detail': verify,
                })
            raise _Rollback()
    except _Rollback:
        pass
    changed = [r for r in rows if r['gross_changed'] or r['esi_change'] or r['pt_changed']
               or r['pf_wage_changed'] or r['verify_salary_structure']]
    return {'run_id': str(run.id), 'month': run.month, 'year': run.year,
            'has_existing_payslips': bool(old), 'employees': len(rows), 'changes': changed}


def run_payroll(payroll_run_id):
    """
    Executes the monthly payroll computation for all eligible employees.
    Atomic, deterministic, and traceable.
    """
    try:
        run = PayrollRun.objects.get(id=payroll_run_id)
    except PayrollRun.DoesNotExist:
        return

    with transaction.atomic():
        Payslip.objects.filter(payroll_run=run).delete()

        # Eligible employees: joined on or before month-end
        # Include active/probation employees, plus any employee who logged attendance in this month
        days_in_month = calendar.monthrange(run.year, run.month)[1]
        start_date = datetime.date(run.year, run.month, 1)
        end_date = datetime.date(run.year, run.month, days_in_month)

        employees = eligible_employees(run)

        payslips_to_create = []
        total_gross = Decimal('0.00')
        total_deductions = Decimal('0.00')
        total_net = Decimal('0.00')
        total_empr_contributions = Decimal('0.00')

        for emp in employees:
            payslip = compute_payslip_for_employee(emp, run)
            if payslip:
                payslips_to_create.append(payslip)
                total_gross += payslip.gross_salary
                total_deductions += payslip.total_deductions
                total_net += payslip.net_salary
                total_empr_contributions += payslip.employer_total_contribution

        if payslips_to_create:
            Payslip.objects.bulk_create(payslips_to_create)

        run.total_gross = total_gross
        run.total_deductions = total_deductions
        run.total_net = total_net
        run.total_employer_contributions = total_empr_contributions
        run.status = 'calculated'
        run.save(update_fields=[
            'total_gross', 'total_deductions', 'total_net',
            'total_employer_contributions', 'status'
        ])

        # Scan for exceptions (missing bank details, PAN, unapproved overtime/leave, negative net pay)
        scan_payroll_exceptions(run.id)


import re as _re
PF_WAGE_NAME_RE = _re.compile(r'(\bda\b|dearness|retaining)', _re.IGNORECASE)


def unflagged_pf_wage_candidates(tenant):
    """Components whose name has 'DA' (whole word), 'dearness' or 'retaining' and aren't flagged as PF wages."""
    from hr.models import SalaryComponent
    out = []
    for c in SalaryComponent.objects.filter(salary_structure__tenant=tenant, counts_as_pf_wages=False,
                                            is_basic=False).select_related('salary_structure'):
        if c.type != 'deduction' and PF_WAGE_NAME_RE.search(c.name or ''):
            out.append(c)
    return out


FIXED_ALLOWANCE_NAMES = {'basic', 'hra', 'special allowance', 'conveyance allowance', 'medical allowance'}


def current_assignment(employee):
    """The employee's current assignment by the #230 tie-break (same one the employee form shows)."""
    from hr.models import LATEST_ASSIGNMENT_ORDER
    return employee.salary_assignments.select_related('salary_structure').order_by(*LATEST_ASSIGNMENT_ORDER).first()


def custom_allowances(assignment):
    """Single source for the employee form, the PF banner and PF flags: custom allowances on an assignment.
    = computed_components keys that are not metadata ('_'), not structure components, not the fixed
    Basic/HRA/Special/Conveyance/Medical rows, with an amount > 0 (a stored 'DA': '0.00' is not an allowance)."""
    if assignment is None:
        return {}
    structure = {c.name for c in assignment.salary_structure.components.all()}
    out, seen = {}, set()
    for name, val in (assignment.computed_components or {}).items():
        n = str(name).strip()
        norm = n.lower().replace('_', ' ')
        if n.startswith('_') or n in structure or norm in FIXED_ALLOWANCE_NAMES or norm in seen:
            continue
        try:
            amt = Decimal(str(val)).quantize(Decimal('0.01'))
        except Exception:
            continue
        if amt > 0:
            seen.add(norm)  # same allowance under two key spellings counts once (the form shows one row)
            out[name] = amt
    return out


def unflagged_custom_pf_wage_candidates(tenant):
    """Employee-level custom allowances (on each employee's latest assignment, not structure components)
    whose name matches DA / dearness / retaining and that aren't flagged as PF wages."""
    from hr.models import EmployeeSalaryAssignment, LATEST_ASSIGNMENT_ORDER
    out, seen = [], set()
    qs = EmployeeSalaryAssignment.objects.filter(employee__tenant=tenant).select_related(
        'employee', 'salary_structure').order_by('employee_id', *LATEST_ASSIGNMENT_ORDER)
    for a in qs:
        if a.employee_id in seen:
            continue
        seen.add(a.employee_id)  # first row per employee = current assignment by the #230 tie-break
        flagged = custom_pf_wage_names(a)
        for name, val in custom_allowances(a).items():
            if name not in flagged and PF_WAGE_NAME_RE.search(str(name)):
                out.append((a, name, val))
    return out
