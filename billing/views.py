from decimal import Decimal

from django.db import DatabaseError, ProgrammingError, transaction
from django.db.models import Count, DecimalField, Exists, ExpressionWrapper, F, OuterRef, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
import logging

from cenvoras.pagination import StandardResultsSetPagination
from inventory.serializers import ProductSerializer

from .models import PurchaseBill, PurchaseBillItem, SalesInvoice, SalesInvoiceItem, PurchaseOrder
from .serializers import PurchaseBillSerializer, SalesInvoiceListSerializer, SalesInvoiceSerializer
from .serializers_purchase_order import PurchaseOrderSerializer


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def purchase_bill_list_create(request):
    tenant = request.user.active_tenant

    if request.method == 'GET':
        page_param = request.GET.get('page')
        limit_param = request.GET.get('limit') or request.GET.get('page_size')
        errors = {}
        if page_param is not None:
            try:
                p = int(page_param)
                if p < 1:
                    errors['page'] = 'Invalid page number.'
            except (ValueError, TypeError):
                errors['page'] = 'Invalid page number.'
        if limit_param is not None:
            try:
                l = int(limit_param)
                if l < 1:
                    errors['limit'] = 'Invalid limit.'
            except (ValueError, TypeError):
                errors['limit'] = 'Invalid limit.'
        if errors:
            return Response({'success': False, 'errors': errors}, status=status.HTTP_400_BAD_REQUEST)

        bills = (
            PurchaseBill.objects.filter(created_by=tenant)
            .select_related('vendor', 'warehouse', 'created_by')
            .order_by('-bill_number', '-created_at')
            .prefetch_related('items__product')
        )
        vendor_filter = request.GET.get('vendor')
        if vendor_filter:
            from .models import Vendor
            vend_obj = Vendor.objects.filter(id=vendor_filter, created_by=tenant).first()
            if vend_obj and vend_obj.name:
                bills = bills.filter(Q(vendor_id=vendor_filter) | Q(vendor__id=vendor_filter) | Q(vendor_name__iexact=vend_obj.name))
            else:
                bills = bills.filter(Q(vendor_id=vendor_filter) | Q(vendor__id=vendor_filter))

        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(bills, request)
        if page is not None:
            serializer = PurchaseBillSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)

        serializer = PurchaseBillSerializer(bills, many=True)
        return Response({'success': True, 'data': serializer.data})

    serializer = PurchaseBillSerializer(data=request.data, context={'request': request})
    if serializer.is_valid():
        serializer.save(created_by=tenant)
        return Response(
            {'success': True, 'message': 'Purchase bill created successfully.', 'data': serializer.data},
            status=status.HTTP_201_CREATED,
        )
    return Response(
        {'success': False, 'message': 'Validation error.', 'errors': serializer.errors},
        status=status.HTTP_400_BAD_REQUEST,
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def purchase_bill_detail(request, pk):
    tenant = request.user.active_tenant
    try:
        bill = PurchaseBill.objects.select_related('warehouse').prefetch_related('items__product').get(pk=pk, created_by=tenant)
    except PurchaseBill.DoesNotExist:
        return Response({'success': False, 'message': 'Purchase bill not found.'}, status=status.HTTP_404_NOT_FOUND)

    serializer = PurchaseBillSerializer(bill)
    return Response({'success': True, 'data': serializer.data})


@api_view(['PUT', 'PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def purchase_bill_update_delete(request, pk):
    tenant = request.user.active_tenant
    try:
        bill = PurchaseBill.objects.get(pk=pk, created_by=tenant)
    except PurchaseBill.DoesNotExist:
        return Response({'success': False, 'message': 'Purchase bill not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method in ['PUT', 'PATCH']:
        if bill.payment_status != 'pending':
            return Response(
                {'success': False, 'message': 'Only pending purchase bills can be edited.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = PurchaseBillSerializer(
            bill,
            data=request.data,
            partial=(request.method == 'PATCH'),
            context={'request': request},
        )
        if serializer.is_valid():
            serializer.save()
            try:
                from inventory.views import invalidate_tenant_catalog
                invalidate_tenant_catalog(getattr(tenant, 'id', None))
            except Exception:
                pass
            return Response({'success': True, 'message': 'Purchase bill updated successfully.', 'data': serializer.data})
        return Response(
            {'success': False, 'message': 'Validation error.', 'errors': serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if bill.payment_status != 'pending':
        return Response(
            {'success': False, 'message': 'Only pending purchase bills can be deleted.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    bill.delete()
    try:
        from inventory.views import invalidate_tenant_catalog
        invalidate_tenant_catalog(getattr(tenant, 'id', None))
    except Exception:
        pass
    return Response({'success': True, 'message': 'Purchase bill deleted successfully.'}, status=status.HTTP_204_NO_CONTENT)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def vendor_products(request):
    vendor_name = request.GET.get('vendor_name', '').strip()
    if not vendor_name:
        return Response({'success': False, 'message': 'vendor_name is required.'}, status=status.HTTP_400_BAD_REQUEST)

    tenant = request.user.active_tenant
    product_ids = (
        PurchaseBillItem.objects.filter(
            purchase_bill__vendor_name=vendor_name,
            purchase_bill__created_by=tenant,
        )
        .values_list('product_id', flat=True)
        .distinct()
    )

    from inventory.models import Product

    products = Product.objects.filter(id__in=product_ids)
    serializer = ProductSerializer(products, many=True)
    return Response(serializer.data)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def purchase_order_list_create(request):
    tenant = request.user.active_tenant

    if request.method == 'GET':
        orders = (
            PurchaseOrder.objects.filter(created_by=tenant)
            .select_related('vendor', 'created_by')
            .order_by('-po_number', '-created_at')
            .prefetch_related('items__product')
        )
        vendor_filter = request.GET.get('vendor')
        if vendor_filter:
            from .models import Vendor
            vend_obj = Vendor.objects.filter(id=vendor_filter, created_by=tenant).first()
            if vend_obj and vend_obj.name:
                orders = orders.filter(Q(vendor_id=vendor_filter) | Q(vendor__id=vendor_filter))
            else:
                orders = orders.filter(vendor_id=vendor_filter)
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(orders, request)
        if page is not None:
            serializer = PurchaseOrderSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)

        serializer = PurchaseOrderSerializer(orders, many=True)
        return Response({'success': True, 'data': serializer.data})

    # Wrap POST handling to capture unexpected server errors for debugging.
    try:
        serializer = PurchaseOrderSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            serializer.save(created_by=tenant)
            return Response(
                {'success': True, 'message': 'Purchase order created successfully.', 'data': serializer.data},
                status=status.HTTP_201_CREATED,
            )
        return Response(
            {'success': False, 'message': 'Validation error.', 'errors': serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except serializers.ValidationError as exc:
        return Response(
            {'success': False, 'message': 'Validation error.', 'errors': getattr(exc, 'detail', str(exc))},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except Exception as exc:
        # Log full exception with traceback to server logs for diagnosis
        logging.exception('Unhandled error creating purchase order')
        # Return limited details to the client for debugging in development only
        return Response(
            {
                'success': False,
                'message': 'Internal server error while creating purchase order.',
                'details': str(exc),
            },
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@api_view(['GET', 'PUT', 'PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def purchase_order_detail(request, pk):
    tenant = request.user.active_tenant
    try:
        po = PurchaseOrder.objects.prefetch_related('items__product').get(pk=pk, created_by=tenant)
    except PurchaseOrder.DoesNotExist:
        return Response({'success': False, 'message': 'Purchase order not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        serializer = PurchaseOrderSerializer(po)
        return Response({'success': True, 'data': serializer.data})

    if request.method in ['PUT', 'PATCH']:
        if po.status not in ['draft', 'sent']:
            return Response({'success': False, 'message': 'Only draft or sent POs can be edited.'}, status=status.HTTP_400_BAD_REQUEST)
        serializer = PurchaseOrderSerializer(po, data=request.data, partial=(request.method == 'PATCH'), context={'request': request})
        if serializer.is_valid():
            serializer.save()
            return Response({'success': True, 'message': 'Purchase order updated successfully.', 'data': serializer.data})
        return Response({'success': False, 'message': 'Validation error.', 'errors': serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

    # DELETE
    if po.status not in ['draft', 'cancelled']:
        return Response({'success': False, 'message': 'Only draft or cancelled POs can be deleted.'}, status=status.HTTP_400_BAD_REQUEST)
    po.delete()
    return Response({'success': True, 'message': 'Purchase order deleted.'}, status=status.HTTP_204_NO_CONTENT)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def purchase_order_convert_to_bill(request, pk):
    """Convert a PurchaseOrder into a PurchaseBill (marking as received)."""
    tenant = request.user.active_tenant
    try:
        po = PurchaseOrder.objects.prefetch_related('items__product').get(pk=pk, created_by=tenant)
    except PurchaseOrder.DoesNotExist:
        return Response({'success': False, 'message': 'Purchase order not found.'}, status=status.HTTP_404_NOT_FOUND)

    if po.status == 'received':
        return Response({'success': False, 'message': 'Purchase order already received.'}, status=status.HTTP_400_BAD_REQUEST)

    # Create PurchaseBill from PO
    bill = PurchaseBill.objects.create(
        bill_number = f'PB-{str(po.id)[:8]}',
        bill_date = timezone.now().date(),
        vendor = po.vendor,
        vendor_name = po.vendor.name if po.vendor else '',
        total_amount = po.total_amount or 0,
        source_purchase_order = po,
        created_by = tenant,
    )

    items_created = 0
    for item in po.items.all():
        PurchaseBillItem.objects.create(
            purchase_bill = bill,
            product = item.product,
            batch = item.batch,
            quantity = item.quantity,
            unit = item.unit,
            price = item.price,
            discount = item.discount,
            tax = item.tax,
            amount = item.amount,
        )
        items_created += 1

    # Mark PO as received
    po.status = 'received'
    po.save(update_fields=['status'])

    serializer = PurchaseBillSerializer(bill)
    return Response({'success': True, 'message': 'Purchase order converted to bill.', 'data': serializer.data})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def sales_invoice_list_create(request):
    tenant = request.user.active_tenant

    if request.method == 'GET':
        try:
            allowed_orderings = {
                'invoice_number', '-invoice_number',
                'invoice_date', '-invoice_date',
                'total_amount', '-total_amount',
                'customer_name', '-customer_name',
                'created_at', '-created_at',
                'status', '-status',
            }
            raw_ordering = (request.GET.get('ordering') or '').strip()
            order_by = [raw_ordering, '-created_at'] if raw_ordering in allowed_orderings else ['-invoice_number', '-created_at']

            untaxed_expr = ExpressionWrapper(
                F('items__quantity') * F('items__price') * (Value(Decimal('1.00')) - Coalesce(F('items__discount'), Value(Decimal('0.00'))) / Value(Decimal('100.00'))),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
            invoices = (
                SalesInvoice.objects.filter(
                    Q(created_by=tenant) | Q(created_by__parent=tenant)
                )
                .select_related('customer', 'warehouse', 'created_by')
                .annotate(
                    item_count=Count('items', distinct=True),
                    untaxed_amount=Coalesce(
                        Sum(untaxed_expr, filter=Q(items__row_type='item')),
                        Value(Decimal('0.00')),
                        output_field=DecimalField(max_digits=14, decimal_places=2),
                    ),
                )
                .order_by(*order_by)
            )
            customer_id = request.GET.get('customer')
            if customer_id:
                from .models import Customer
                cust_obj = Customer.objects.filter(id=customer_id, created_by=tenant).first()
                if cust_obj and cust_obj.name:
                    invoices = invoices.filter(
                        Q(customer_id=customer_id) | Q(customer__id=customer_id) |
                        (Q(customer__isnull=True) & Q(customer_name__iexact=cust_obj.name))
                    )
                else:
                    invoices = invoices.filter(Q(customer_id=customer_id) | Q(customer__id=customer_id))

            status_filter = request.GET.get('status')
            if status_filter and status_filter != 'all':
                invoices = invoices.filter(status=status_filter)

            search_query = request.GET.get('search', '').strip()
            if search_query:
                item_match = SalesInvoiceItem.objects.filter(
                    sales_invoice=OuterRef('pk'),
                ).filter(
                    Q(product__name__icontains=search_query) |
                    Q(description__icontains=search_query)
                )
                invoices = invoices.filter(
                    Q(invoice_number__icontains=search_query) |
                    Q(customer_name__icontains=search_query) |
                    Q(customer__name__icontains=search_query) |
                    Q(po_number__icontains=search_query) |
                    Q(challan_number__icontains=search_query) |
                    Exists(item_match)
                )

            paginator = StandardResultsSetPagination()
            page = paginator.paginate_queryset(invoices, request)
            if page is not None:
                serializer = SalesInvoiceListSerializer(page, many=True)
                return paginator.get_paginated_response(serializer.data)

            serializer = SalesInvoiceListSerializer(invoices, many=True)
            return Response(serializer.data)
        except (ProgrammingError, DatabaseError) as exc:
            return Response(
                {
                    'error': 'Sales invoices unavailable due to database schema mismatch.',
                    'details': str(exc),
                    'action': 'Run migrations in backend container and retry.',
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

    from billing.sequence_service import (
        assign_document_number,
        sync_sequence_after_creation,
        get_tenant_full_prefix,
        DuplicateDocumentNumber,
    )
    from django.db import transaction

    data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
    invoice_number = (data.get('invoice_number') or '').strip()
    full_prefix = get_tenant_full_prefix(tenant, document_type='sales_invoice', is_draft=False)
    doc_status = data.get('status') or 'final'

    with transaction.atomic():
        try:
            invoice_number = assign_document_number(
                tenant,
                'sales_invoice',
                invoice_number,
                status=doc_status,
                prefix=full_prefix,
                on_collision='conflict',
                require_placeholder=True,
            )
        except DuplicateDocumentNumber as exc:
            return Response(
                {'error': 'Invoice number already exists', 'details': str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        data['invoice_number'] = invoice_number

        serializer = SalesInvoiceSerializer(data=data, context={'request': request})
        if serializer.is_valid():
            serializer.save(created_by=tenant)
            sync_sequence_after_creation(tenant, 'sales_invoice', full_prefix, invoice_number)
            return Response(serializer.data, status=status.HTTP_201_CREATED)

        # is_valid() does not raise — mark the atomic block for rollback so any
        # side effects during validation (e.g. product auto-create) are undone.
        transaction.set_rollback(True)
        return Response({'error': 'Validation failed', 'details': serializer.errors}, status=status.HTTP_400_BAD_REQUEST)



@api_view(['GET'])
@permission_classes([IsAuthenticated])
def sales_invoice_detail(request, pk):
    tenant = request.user.active_tenant
    try:
        invoice = SalesInvoice.objects.select_related('customer', 'warehouse', 'created_by', 'meta').prefetch_related('items__product', 'items__product__meta', 'items__batch', 'source_delivery_challans__items__product').get(pk=pk, created_by=tenant)
    except SalesInvoice.DoesNotExist:
        return Response({'error': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

    serializer = SalesInvoiceSerializer(invoice, context={'request': request})
    return Response(serializer.data)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def sales_invoice_pdf_download(request, pk):
    from django.http import HttpResponse
    from django.db.models import Q

    tenant = request.user.active_tenant
    is_html_post = request.method == 'POST' and isinstance(request.data, dict) and bool(request.data.get('html'))

    try:
        base_qs = SalesInvoice.objects.filter(Q(pk=pk) & (Q(created_by=tenant) | Q(created_by__parent=tenant)))
        if is_html_post:
            invoice = base_qs.only('id', 'invoice_number').get()
        else:
            invoice = base_qs.select_related('customer', 'warehouse', 'created_by', 'meta').prefetch_related(
                'items__product', 'items__product__meta', 'items__batch'
            ).get()
    except SalesInvoice.DoesNotExist:
        return Response({'error': 'Invoice not found.'}, status=status.HTTP_404_NOT_FOUND)

    # If client passed rendered HTML of the exact template preview, generate pixel-perfect vector PDF
    if is_html_post:
        try:
            from billing.html_pdf_service import get_or_render_html_pdf
            pdf_bytes = get_or_render_html_pdf(
                request.data['html'],
                tenant=tenant,
                document_type='invoice',
                invoice_obj=invoice,
            )
            filename = f"invoice-{invoice.invoice_number or invoice.id}.pdf"
            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            response['Content-Length'] = len(pdf_bytes)
            return response
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"HTML vector PDF rendering failed: {e}")
            return Response(
                {'error': f'Server vector PDF rendering unavailable: {str(e)}', 'fallback_client': True},
                status=status.HTTP_501_NOT_IMPLEMENTED
            )

    template_data = None
    if request.method == 'POST':
        template_data = request.data.get('template') if (isinstance(request.data, dict) and 'template' in request.data) else request.data
    elif request.GET.get('primary_color'):
        template_data = {
            'colors': {
                'primary': request.GET.get('primary_color'),
                'secondary': request.GET.get('secondary_color'),
                'tableHeader': request.GET.get('table_header'),
                'tableBorder': request.GET.get('table_border'),
                'totalRow': request.GET.get('total_row'),
                'totalText': request.GET.get('total_text'),
            },
            'layoutType': request.GET.get('layout_type', 'classic'),
        }

    from billing.invoice_pdf_service import get_or_render_invoice_pdf
    pdf_bytes = get_or_render_invoice_pdf(
        invoice_obj=invoice,
        tenant=tenant,
        document_type='invoice',
        template_data=template_data,
    )

    filename = f"invoice-{invoice.invoice_number or invoice.id}.pdf"
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Content-Length'] = len(pdf_bytes)
    return response


@api_view(['PUT', 'PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def sales_invoice_update_delete(request, pk):
    tenant = request.user.active_tenant
    try:
        invoice = SalesInvoice.objects.get(pk=pk, created_by=tenant)
    except SalesInvoice.DoesNotExist:
        return Response({'error': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method in ['PUT', 'PATCH']:
        if invoice.payment_status == 'paid':
            return Response({'error': 'Paid sales invoices cannot be edited.'}, status=status.HTTP_400_BAD_REQUEST)

        from billing.sync_service import ChallanStockConfirmationRequired
        with transaction.atomic():
            serializer = SalesInvoiceSerializer(
                invoice,
                data=request.data,
                partial=(request.method == 'PATCH'),
                context={'request': request},
            )
            if serializer.is_valid():
                try:
                    serializer.save()
                    return Response(serializer.data)
                except ChallanStockConfirmationRequired as exc:
                    transaction.set_rollback(True)
                    return Response(
                        {
                            'requires_stock_confirmation': True,
                            'code': 'CHALLAN_STOCK_REDUCTION_CONFIRM',
                            'message': exc.message,
                            'stock_warnings': exc.warnings,
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
            transaction.set_rollback(True)
            return Response(
                {'error': 'Validation failed', 'details': serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

    if invoice.payment_status != 'pending':
        return Response({'error': 'Only pending sales invoices can be deleted.'}, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        invoice.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_next_invoice_number(request):
    from billing.sequence_service import preview_next_number

    prefix = request.GET.get('prefix', 'INV-')
    tenant = request.user.active_tenant
    is_draft = request.GET.get('is_draft', 'false').lower() in ('true', '1')

    next_number, suffix = preview_next_number(
        tenant=tenant,
        document_type='sales_invoice',
        prefix=prefix,
        is_draft=is_draft,
    )

    return Response(
        {
            'success': True,
            'next_number': next_number,
            'suffix': suffix,
        }
    )



@api_view(['GET'])
@permission_classes([IsAuthenticated])
def sales_summary_analytics(request):
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')

    tenant = request.user.active_tenant
    import logging
    logger = logging.getLogger(__name__)
    logger.info(f"Sales Analytics Request - start_date: {start_date}, end_date: {end_date}, tenant: {tenant.email}")

    # Filter for invoices created by the owner OR any of their team members
    from django.db.models import Q
    base_qs = SalesInvoice.objects.filter(
        Q(created_by=tenant) | Q(created_by__parent=tenant),
        status='final',
    )

    qs = base_qs
    if start_date:
        qs = qs.filter(invoice_date__gte=start_date)
    if end_date:
        qs = qs.filter(invoice_date__lte=end_date)

    # Calculate using Python sum for absolute parity with the list and count
    all_qs_invoices = list(qs.only('total_amount'))
    total_revenue = sum((inv.total_amount for inv in all_qs_invoices), Decimal('0'))
    total_invoices = len(all_qs_invoices)
    
    logger.info(f"Sales Analytics Result - count: {total_invoices}, total: {total_revenue}")

    from zoneinfo import ZoneInfo
    now = timezone.now().astimezone(ZoneInfo('Asia/Kolkata'))
    today_ist = now.date()
    this_month_start = today_ist.replace(day=1)
    this_month_qs = base_qs.filter(
        invoice_date__gte=this_month_start,
        invoice_date__lte=today_ist,
    )

    this_month_invoices_list = list(this_month_qs.only('total_amount'))
    this_month_revenue = sum((inv.total_amount for inv in this_month_invoices_list), Decimal('0'))
    this_month_invoices = len(this_month_invoices_list)

    from billing.models_returns import CreditNote
    from billing.sales_metrics import sales_mtd
    # Subtract returns for accuracy - also scoped to tenant+team
    returns_base_qs = CreditNote.objects.filter(
        Q(created_by=tenant) | Q(created_by__parent=tenant)
    )
    
    returns_qs = returns_base_qs
    if start_date:
        returns_qs = returns_qs.filter(date__gte=start_date)
    if end_date:
        returns_qs = returns_qs.filter(date__lte=end_date)
    total_returns = returns_qs.aggregate(total=Sum('total_amount'))['total'] or 0
    
    mtd = sales_mtd(tenant)

    return Response(
        {
            'success': True,
            # Period revenue is net of credit notes in the same date filter
            'total_revenue': float(total_revenue - total_returns),
            'total_invoices': total_invoices,
            # MTD net = shared sales_metrics (dashboard / AI / sales page parity)
            'this_month_revenue': float(mtd['net']),
            'this_month_revenue_gross': float(mtd['gross']),
            'this_month_revenue_net': float(mtd['net']),
            'this_month_invoices': int(mtd['count']),
            'sales_mtd': mtd,
            'sales_label': mtd.get('label'),
        }
    )


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def recalculate_invoice_totals(request):
    tenant = request.user.active_tenant
    invoices = SalesInvoice.objects.filter(
        Q(created_by=tenant) | Q(created_by__parent=tenant)
    )
    fixed_count = 0

    for invoice in invoices:
        items_total = sum(Decimal(str(item.amount or 0)) for item in invoice.items.all())
        if invoice.total_amount != items_total:
            invoice.total_amount = items_total
            invoice.save(update_fields=['total_amount'])
            fixed_count += 1

    return Response({'success': True, 'message': f'Fixed {fixed_count} invoices with incorrect totals'})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def evaluate_invoice_schemes(request):
    """
    Evaluates promotional schemes (BOGO, percentage discounts, flat discounts)
    for invoice line items before saving.
    """
    tenant = getattr(request.user, 'active_tenant', request.user)
    items = request.data.get('items', [])
    evaluation_date_str = request.data.get('invoice_date')
    evaluation_date = None
    if evaluation_date_str:
        try:
            from datetime import datetime
            evaluation_date = datetime.strptime(str(evaluation_date_str)[:10], '%Y-%m-%d').date()
        except Exception:
            evaluation_date = None

    from .scheme_service import evaluate_schemes_for_items
    result = evaluate_schemes_for_items(tenant=tenant, items=items, evaluation_date=evaluation_date)
    return Response(result)
