from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.decorators import api_view, permission_classes
from .models import SalesInvoice, SalesInvoiceItem, Customer, BillPaymentStatus
from django.utils import timezone
from django.db.models import Sum, F, DecimalField, Value, ExpressionWrapper, Q
from django.db.models.functions import Coalesce
from decimal import Decimal
from django.core.cache import cache

from cenvoras.cache_utils import CACHE_TTL_MEDIUM, cache_get_or_set, tenant_cache_key

@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def overdue_bills_report(request):
    """Get overdue invoices with true invoice-level outstanding amounts."""
    today = timezone.now().date()
    tenant = getattr(request.user, 'active_tenant', request.user)
    selected_customer_id = request.query_params.get('customer') or 'all'
    cache_key = tenant_cache_key('billing', tenant.id, 'overdue-bills', selected_customer_id)

    if str(request.query_params.get('refresh', '')).lower() == 'true':
        cache.delete(cache_key)

    def build_report():
        outstanding_expr = ExpressionWrapper(
            Coalesce(F('total_amount'), Value(0, output_field=DecimalField(max_digits=12, decimal_places=2))) -
            Coalesce(F('amount_paid'), Value(0, output_field=DecimalField(max_digits=12, decimal_places=2))),
            output_field=DecimalField(max_digits=12, decimal_places=2)
        )

        overdue_invoices = (
            SalesInvoice.objects.filter(
                created_by=tenant,
                payment_status__in=[BillPaymentStatus.PENDING, BillPaymentStatus.PARTIAL_PAID],
            )
            .exclude(status='draft')
            .filter(
                Q(due_date__lt=today) |
                (Q(due_date__isnull=True) & Q(invoice_date__lt=today))
            )
            .annotate(outstanding_amount=outstanding_expr)
            .filter(outstanding_amount__gt=0)
            .select_related('customer')
            .order_by('due_date')
        )

        if request.query_params.get('customer'):
            overdue_invoices = overdue_invoices.filter(customer_id=request.query_params.get('customer'))

        # Retest item 2a: outstanding is net of receipts AND linked credit notes (ledger formula).
        from .balance_sync import invoice_outstanding_map
        overdue_invoices = list(overdue_invoices)
        net_map = invoice_outstanding_map(overdue_invoices)
        data = []
        for invoice in overdue_invoices:
            invoice.outstanding_amount = net_map[invoice.id]
            if invoice.outstanding_amount <= 0:
                continue
            due_date = invoice.due_date
            data.append({
                'id': str(invoice.id),
                'invoice_number': invoice.invoice_number,
                'invoice_date': invoice.invoice_date,
                'due_date': due_date,
                'days_overdue': (today - due_date).days if due_date else 0,
                'customer_id': str(invoice.customer_id) if invoice.customer_id else None,
                'customer_name': invoice.customer.name if invoice.customer else (invoice.customer_name or 'Unknown Customer'),
                'total_amount': float(invoice.total_amount or 0),
                'amount_paid': float(invoice.amount_paid or 0),
                'outstanding_amount': float(invoice.outstanding_amount or 0),
                'payment_status': invoice.payment_status,
            })

        return {
            'count': len(data),
            'total_overdue_amount': float(sum((Decimal(str(item['outstanding_amount'])) for item in data), Decimal('0'))),
            'results': data,
        }

    return Response(cache_get_or_set(cache_key, CACHE_TTL_MEDIUM, build_report))


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def customer_balance_reconciliation(request):
    """
    Compare customer current balance vs sum of invoice outstanding.
    Positive `unapplied_credit` means payment/credit exists without invoice linkage.
    Positive `unmapped_debit` means customer balance exceeds open invoices.
    """
    tenant = getattr(request.user, 'active_tenant', request.user)
    selected_customer_id = request.query_params.get('customer') or 'all'
    cache_key = tenant_cache_key('billing', tenant.id, 'customer-reconciliation', selected_customer_id)

    def build_report():
        customers = Customer.objects.filter(created_by=tenant).order_by('name')
        invoices = SalesInvoice.objects.filter(created_by=tenant, status='final')

        if request.query_params.get('customer'):
            customer_id = request.query_params.get('customer')
            customers = customers.filter(id=customer_id)
            invoices = invoices.filter(customer_id=customer_id)

        # Retest item 2b: invoice outstanding is net of linked credit notes, and the customer
        # balance comes from the shared ledger formula (opening + invoices + DNs - receipts - CNs).
        from .balance_sync import customer_balance_breakdown, invoice_outstanding_map
        inv_list = list(invoices.only('id', 'customer_id', 'total_amount', 'amount_paid'))
        inv_map = invoice_outstanding_map(inv_list)
        outstanding_by_customer = {}
        for inv in inv_list:
            if inv.customer_id:
                outstanding_by_customer[inv.customer_id] = (
                    outstanding_by_customer.get(inv.customer_id, Decimal('0')) + inv_map[inv.id])
        breakdown = customer_balance_breakdown(tenant, customer_ids=list(customers.values_list('id', flat=True)))

        rows = []
        total_unapplied_credit = Decimal('0')
        total_unmapped_debit = Decimal('0')

        for customer in customers:
            current_balance = breakdown.get(customer.id, {}).get('outstanding', Decimal('0'))
            invoice_outstanding = Decimal(str(outstanding_by_customer.get(customer.id, Decimal('0')) or 0))
            difference = invoice_outstanding - current_balance

            unapplied_credit = difference if difference > 0 else Decimal('0')
            unmapped_debit = (-difference) if difference < 0 else Decimal('0')

            total_unapplied_credit += unapplied_credit
            total_unmapped_debit += unmapped_debit

            rows.append({
                'customer_id': str(customer.id),
                'customer_name': customer.name,
                'current_balance': float(current_balance),
                'invoice_outstanding': float(invoice_outstanding),
                'difference': float(difference),
                'unapplied_credit': float(unapplied_credit),
                'unmapped_debit': float(unmapped_debit),
            })

        rows.sort(key=lambda item: abs(item['difference']), reverse=True)

        return {
            'count': len(rows),
            'summary': {
                'total_unapplied_credit': float(total_unapplied_credit),
                'total_unmapped_debit': float(total_unmapped_debit),
                'net_reconciliation_gap': float(total_unmapped_debit - total_unapplied_credit),
            },
            'results': rows,
        }

    return Response(cache_get_or_set(cache_key, CACHE_TTL_MEDIUM, build_report))


# =============================================================================
# Feature 15: Item-Wise Goods Account (P&L per Product)
# =============================================================================
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def item_wise_pl_report(request):
    """
    Item-wise Profit & Loss.
    For each product, calculate total revenue, cost, and profit from invoice items.
    Optional: ?from=YYYY-MM-DD&to=YYYY-MM-DD
    """
    tenant = getattr(request.user, 'active_tenant', request.user)
    cache_key = tenant_cache_key(
        'billing',
        tenant.id,
        'item-wise-pl',
        request.query_params.get('from', 'all'),
        request.query_params.get('to', 'all'),
    )

    def build_report():
        queryset = SalesInvoiceItem.objects.filter(
            sales_invoice__created_by=tenant,
            sales_invoice__status='final',
        ).exclude(row_type='note').select_related('sales_invoice', 'product', 'batch')

        # Date filters
        date_from = request.query_params.get('from')
        date_to = request.query_params.get('to')
        if date_from:
            queryset = queryset.filter(sales_invoice__invoice_date__gte=date_from)
        if date_to:
            queryset = queryset.filter(sales_invoice__invoice_date__lte=date_to)

        # Group by product
        from collections import defaultdict
        product_data = defaultdict(lambda: {'revenue': 0, 'cost': 0, 'qty_sold': 0, 'product_name': '', 'unit': ''})

        items = queryset.select_related('product', 'batch')
        for item in items:
            if not item.product:
                continue
            pid = str(item.product.id)
            product_data[pid]['product_name'] = item.product.name
            product_data[pid]['unit'] = item.unit or item.product.unit
            qty = Decimal(str(item.quantity or 0))
            product_data[pid]['qty_sold'] += float(qty)
            
            # Revenue = (quantity * price - discount), before tax
            sale_price = Decimal(str(item.price or 0))
            discount = Decimal(str(item.discount or 0))
            base_amount = qty * sale_price
            discount_amount = (base_amount * discount) / Decimal('100')
            line_revenue = base_amount - discount_amount
            product_data[pid]['revenue'] += float(line_revenue)

            # Cost: batch.cost_price -> product.price -> product.sale_price (fallback)
            if item.batch and item.batch.cost_price:
                cost_per_unit = float(item.batch.cost_price)
            elif item.product.price:
                cost_per_unit = float(item.product.price)
            else:
                # Fallback to sale_price if no cost data
                cost_per_unit = float(item.product.sale_price or 0)
            product_data[pid]['cost'] += cost_per_unit * float(qty)

        results = []
        for pid, d in product_data.items():
            profit = d['revenue'] - d['cost']
            margin = (profit / d['revenue'] * 100) if d['revenue'] else 0
            results.append({
                'product_id': pid,
                'product_name': d['product_name'],
                'unit': d['unit'],
                'qty_sold': d['qty_sold'],
                'revenue': round(d['revenue'], 2),
                'cost': round(d['cost'], 2),
                'profit': round(profit, 2),
                'margin_pct': round(margin, 1),
            })

        # Sort by profit descending
        results.sort(key=lambda x: x['profit'], reverse=True)

        total_revenue = sum(r['revenue'] for r in results)
        total_cost = sum(r['cost'] for r in results)
        total_profit = sum(r['profit'] for r in results)

        return {
            'count': len(results),
            'summary': {
                'total_revenue': round(total_revenue, 2),
                'total_cost': round(total_cost, 2),
                'total_profit': round(total_profit, 2),
                'overall_margin_pct': round((total_profit / total_revenue * 100) if total_revenue else 0, 1),
            },
            'results': results,
        }

    return Response(cache_get_or_set(cache_key, CACHE_TTL_MEDIUM, build_report))
