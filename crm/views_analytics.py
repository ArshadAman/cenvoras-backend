from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, DecimalField, Q, Sum, Value
from django.db.models.functions import Coalesce, TruncMonth
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from crm.cache import get_cached_dashboard_summary
from crm.ml_forecast import forecast_monthly_revenue
from crm.models import AgencyInvoice, AgencyQuote, Deal
from crm.permissions import IsCRMTenantMember
from lead_ops.models import Lead, LeadCallLog
from lead_ops.permissions import get_active_tenant


def _cutoff_for_range(range_key: str):
    now = timezone.now()
    if range_key == '7d':
        return now - timedelta(days=7)
    if range_key == '30d':
        return now - timedelta(days=30)
    if range_key == '90d':
        return now - timedelta(days=90)
    return None


def _build_meta_ads_roi(tenant, start_date):
    from crm.models import AgencyPayment, Deal, MetaAdConnection, MetaAdInsightDaily

    has_conn = MetaAdConnection.objects.filter(tenant=tenant, status='active').exists()
    if not has_conn:
        return {'has_connection': False}

    since = start_date.date() if start_date else (timezone.now().date() - timedelta(days=30))
    agg = MetaAdInsightDaily.objects.filter(tenant=tenant, date__gte=since).aggregate(
        spend=Coalesce(Sum('spend'), Value(0, output_field=DecimalField())),
        leads=Coalesce(Sum('leads_count'), Value(0)),
    )
    spend = float(agg['spend'] or 0)
    leads = int(agg['leads'] or 0)
    won_rev = float(
        Deal.objects.filter(
            tenant=tenant,
            source='meta_ads',
            stage__is_won=True,
            updated_at__date__gte=since,
        ).aggregate(rev=Coalesce(Sum('value'), Value(0, output_field=DecimalField())))['rev']
        or 0
    )
    collected_rev = float(
        AgencyPayment.objects.filter(
            tenant=tenant,
            invoice__deal__source='meta_ads',
            payment_date__gte=since,
        ).aggregate(amt=Coalesce(Sum('amount'), Value(0, output_field=DecimalField())))['amt']
        or 0
    )
    return {
        'has_connection': True,
        'has_data': True,
        'spend': round(spend, 2),
        'leads': leads,
        'won_revenue': round(won_rev, 2),
        'pipeline_roas': round(won_rev / spend, 2) if spend > 0 else 0.0,
        'won_roas': round(won_rev / spend, 2) if spend > 0 else 0.0,
        'collected_revenue': round(collected_rev, 2),
        'cash_collected': round(collected_rev, 2),
        'cash_roas': round(collected_rev / spend, 2) if spend > 0 else 0.0,
    }


class CRMSmartDashboardAPIView(APIView):
    """Cached CRM Smart Dashboard mirroring ERP's smart_dashboard pattern."""

    permission_classes = [IsCRMTenantMember]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        range_key = request.query_params.get('range', '30d')
        if range_key not in ('7d', '30d', '90d', 'all'):
            range_key = '30d'
        refresh = request.query_params.get('refresh') in ('1', 'true', 'True')

        def _build():
            cutoff = _cutoff_for_range(range_key)
            deal_qs = Deal.objects.filter(tenant=tenant, is_deleted=False)
            if cutoff:
                deal_qs = deal_qs.filter(created_at__gte=cutoff)

            agg = deal_qs.aggregate(
                open_count=Count('id', filter=Q(status='open')),
                open_value=Coalesce(Sum('value', filter=Q(status='open')), Decimal('0.00')),
                won_count=Count('id', filter=Q(status='won')),
                won_value=Coalesce(Sum('value', filter=Q(status='won')), Decimal('0.00')),
                lost_count=Count('id', filter=Q(status='lost')),
                rotten_count=Count('id', filter=Q(status='open', is_rotten=True)),
            )
            closed_total = agg['won_count'] + agg['lost_count']
            win_rate = round((agg['won_count'] / closed_total) * 100.0, 1) if closed_total else 0.0

            stage_funnel = list(
                deal_qs.filter(status='open')
                .values('stage_id', 'stage__name', 'stage__color', 'stage__win_probability')
                .annotate(count=Count('id'), total_value=Coalesce(Sum('value'), Decimal('0.00')))
                .order_by('stage__order')
            )
            weighted_pipeline = sum(
                (Decimal(str(s['total_value'])) * Decimal(s['stage__win_probability'] or 0) / Decimal('100'))
                for s in stage_funnel
            )

            source_roi = list(
                deal_qs.values('source')
                .annotate(
                    deals_count=Count('id'),
                    won_value=Coalesce(Sum('value', filter=Q(status='won')), Decimal('0.00')),
                )
                .order_by('-won_value')[:10]
            )

            call_qs = LeadCallLog.objects.filter(lead__campaign__group__tenant=tenant)
            if cutoff:
                call_qs = call_qs.filter(called_at__gte=cutoff)
            call_dispositions = list(
                call_qs.values('outcome').annotate(count=Count('id')).order_by('-count')
            )
            lead_qs = Lead.objects.filter(campaign__group__tenant=tenant).exclude(latest_call_outcome='')
            if cutoff:
                lead_qs = lead_qs.filter(called_at__gte=cutoff)
            unique_lead_dispositions = list(
                lead_qs.values('latest_call_outcome').annotate(count=Count('id')).order_by('-count')
            )

            quote_agg = AgencyQuote.objects.filter(tenant=tenant).aggregate(
                total_quotes=Count('id'),
                accepted_quotes=Count('id', filter=Q(status='accepted')),
            )
            inv_agg = AgencyInvoice.objects.filter(tenant=tenant).aggregate(
                paid_total=Coalesce(Sum('amount_paid'), Decimal('0.00')),
                outstanding_total=Coalesce(Sum('balance_due', filter=Q(status__in=['sent', 'partial', 'overdue'])), Decimal('0.00')),
            )

            return {
                'range': range_key,
                'pipeline': {
                    'open_count': agg['open_count'],
                    'open_value': float(agg['open_value']),
                    'weighted_value': float(round(weighted_pipeline, 2)),
                    'won_count': agg['won_count'],
                    'won_value': float(agg['won_value']),
                    'lost_count': agg['lost_count'],
                    'rotten_count': agg['rotten_count'],
                    'win_rate_pct': win_rate,
                },
                'stage_funnel': [
                    {
                        'stage_id': str(s['stage_id']),
                        'stage_name': s['stage__name'],
                        'color': s['stage__color'],
                        'count': s['count'],
                        'total_value': float(s['total_value']),
                    }
                    for s in stage_funnel
                ],
                'source_roi': [
                    {
                        'source': s['source'] or 'direct',
                        'deals_count': s['deals_count'],
                        'won_value': float(s['won_value']),
                    }
                    for s in source_roi
                ],
                'call_dispositions': call_dispositions,
                'unique_lead_dispositions': [
                    {'outcome': row['latest_call_outcome'], 'count': row['count']}
                    for row in unique_lead_dispositions
                ],
                'metric_definitions': {
                    'open_pipeline': {
                        'numerator': 'SUM(value) of open deals in selected window',
                        'denominator': 'Open deal count in selected window',
                        'rule': 'Excludes won, lost, and soft-deleted deals.',
                    },
                    'weighted_pipeline': {
                        'numerator': 'SUM(stage_value * stage.win_probability / 100)',
                        'denominator': 'Open pipeline value',
                        'rule': 'Weighted by each open deal stage win_probability.',
                    },
                    'win_rate_pct': {
                        'numerator': 'Won deals count',
                        'denominator': 'Won + Lost deals count',
                        'rule': 'Closed deals only; open deals are excluded from denominator.',
                    },
                    'call_dispositions': {
                        'numerator': 'Total LeadCallLog dial attempts per outcome',
                        'denominator': 'All logged calls in selected window',
                        'rule': 'Counts every call attempt; see unique_lead_dispositions for unique leads.',
                    },
                    'unique_lead_dispositions': {
                        'numerator': 'Unique leads by latest_call_outcome',
                        'denominator': 'Unique called leads in selected window',
                        'rule': 'Each lead counted once under its latest call outcome.',
                    },
                },
                'agency_billing': {
                    'total_quotes': quote_agg['total_quotes'],
                    'accepted_quotes': quote_agg['accepted_quotes'],
                    'paid_total': float(inv_agg['paid_total']),
                    'outstanding_total': float(inv_agg['outstanding_total']),
                },
                'meta_ads_roi': _build_meta_ads_roi(tenant, cutoff),
            }

        if refresh:
            return Response(_build())
        return Response(get_cached_dashboard_summary(tenant.id, range_key, _build))


class CRMRevenueForecastAPIView(APIView):
    """Classical ML revenue forecasting using historical won deals + open pipeline."""

    permission_classes = [IsCRMTenantMember]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        monthly_won = list(
            Deal.objects.filter(tenant=tenant, is_deleted=False, status='won', closed_at__isnull=False)
            .annotate(month=TruncMonth('closed_at'))
            .values('month')
            .annotate(revenue=Coalesce(Sum('value'), Decimal('0.00')))
            .order_by('month')
        )
        history = [float(row['revenue']) for row in monthly_won[-12:]]

        open_weighted = list(
            Deal.objects.filter(tenant=tenant, is_deleted=False, status='open', expected_close_date__isnull=False)
            .annotate(month=TruncMonth('expected_close_date'))
            .values('month', 'stage__win_probability')
            .annotate(val=Coalesce(Sum('value'), Decimal('0.00')))
            .order_by('month')
        )
        pipe_by_month: dict[str, float] = {}
        for row in open_weighted:
            m_key = row['month'].isoformat()
            prob = float(row['stage__win_probability'] or 0) / 100.0
            pipe_by_month[m_key] = pipe_by_month.get(m_key, 0.0) + float(row['val']) * prob

        result = forecast_monthly_revenue(
            historical_monthly=history,
            open_pipeline_by_month=list(pipe_by_month.values())[:3],
            horizon_months=3,
        )
        return Response(result)


class CRMRepLeaderboardAPIView(APIView):
    """Rep performance leaderboard across Deals won and Cold Calls logged."""

    permission_classes = [IsCRMTenantMember]

    def get(self, request):
        tenant = get_active_tenant(request.user)
        range_key = request.query_params.get('range', '30d')
        cutoff = _cutoff_for_range(range_key)

        deal_qs = Deal.objects.filter(tenant=tenant, is_deleted=False, owner__isnull=False)
        if cutoff:
            deal_qs = deal_qs.filter(created_at__gte=cutoff)

        deal_rows = list(
            deal_qs.values('owner_id', 'owner__first_name', 'owner__last_name', 'owner__username')
            .annotate(
                deals_won=Count('id', filter=Q(status='won')),
                revenue_closed=Coalesce(Sum('value', filter=Q(status='won')), Decimal('0.00')),
                open_deals=Count('id', filter=Q(status='open')),
            )
            .order_by('-revenue_closed', '-deals_won')[:25]
        )

        call_qs = LeadCallLog.objects.filter(lead__campaign__group__tenant=tenant, caller__isnull=False)
        if cutoff:
            call_qs = call_qs.filter(called_at__gte=cutoff)
        call_rows = {
            str(r['caller__user_id']): r
            for r in call_qs.values('caller__user_id').annotate(
                calls_made=Count('id'),
                interested=Count('id', filter=Q(outcome='interested')),
            )
        }

        leaderboard = []
        for row in deal_rows:
            uid = str(row['owner_id'])
            name = f"{row['owner__first_name']} {row['owner__last_name']}".strip() or row['owner__username']
            calls_info = call_rows.get(uid, {})
            calls_made = calls_info.get('calls_made', 0)
            interested = calls_info.get('interested', 0)
            leaderboard.append({
                'user_id': uid,
                'name': name,
                'deals_won': row['deals_won'],
                'open_deals': row['open_deals'],
                'revenue_closed': float(row['revenue_closed']),
                'calls_made': calls_made,
                'interested_rate_pct': round((interested / calls_made) * 100.0, 1) if calls_made else 0.0,
            })

        return Response({'range': range_key, 'leaderboard': leaderboard})
