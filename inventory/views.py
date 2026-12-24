from billing.uqc import to_qty
import csv
import hashlib
import json
import logging
import os
import tempfile
import urllib.parse
from celery.result import AsyncResult

from django.core.cache import cache
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.decorators import api_view, permission_classes
from django.http import HttpResponse
from django.utils import timezone
from datetime import timedelta
from django.db import IntegrityError, transaction
from decimal import Decimal
from django.db.models import Q, Sum, F, Value, DecimalField
from django.db.models.functions import Coalesce
from cenvoras.cache_utils import CACHE_TTL_MEDIUM, cache_get_or_set, tenant_cache_key
from .models import Product, Warehouse, StockPoint, StockTransfer, ProductBatch
from .models_pricing import PriceList, Scheme
from .serializers import (
    ProductSerializer, WarehouseSerializer, StockPointSerializer, 
    StockTransferSerializer, ProductBatchSerializer,
    PriceListSerializer, SchemeSerializer

)
from django_filters.rest_framework import DjangoFilterBackend

from rest_framework import filters

logger = logging.getLogger(__name__)


def _product_template_fields():
    fields = []
    for field in Product._meta.concrete_fields:
        if field.name in {'id', 'created_by'}:
            continue
        if not field.editable:
            continue
        # Expose user-facing pricing key while keeping DB column intact.
        fields.append('cost_price' if field.name == 'price' else field.name)
    return fields


def _decode_csv_bytes(raw_bytes):
    """Decode CSV bytes from common spreadsheet exports."""
    # Try strict/common encodings first; latin-1 is the final permissive fallback.
    for encoding in ('utf-8-sig', 'utf-16', 'utf-16le', 'utf-16be', 'cp1252', 'latin-1'):
        try:
            text = raw_bytes.decode(encoding)
            # Strip null chars often seen when utf-16 is decoded with non-utf-16 parsers.
            return text.replace('\x00', '')
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError('csv', raw_bytes, 0, 1, 'unable to decode with supported encodings')


def _normalize_idempotency_payload(payload):
    if payload is None:
        return '{}'

    if hasattr(payload, 'dict'):
        payload = payload.dict()

    return json.dumps(payload, sort_keys=True, separators=(',', ':'), default=str)


def get_tenant_catalog_version(tenant_id):
    """
    Returns the integer cache version counter for a tenant.
    Provides O(1) instant cache invalidation without key scanning.
    """
    if not tenant_id:
        return 1
    tenant_id_str = str(getattr(tenant_id, 'id', tenant_id))
    version_key = f'inventory:tenant:{tenant_id_str}:catalog_version'
    ver = cache.get(version_key)
    if ver is None:
        ver = 1
        cache.set(version_key, ver, timeout=86400 * 30)
    return ver


def invalidate_tenant_catalog(tenant_id):
    """
    Increments the tenant's catalog cache version.
    Instantly invalidates all cached searches and catalog lists for this tenant
    with mathematical zero impact on any other tenant.
    """
    if not tenant_id:
        return
    tenant_id_str = str(getattr(tenant_id, 'id', tenant_id))
    version_key = f'inventory:tenant:{tenant_id_str}:catalog_version'
    try:
        cache.incr(version_key)
    except Exception:
        cache.set(version_key, int(timezone.now().timestamp()), timeout=86400 * 30)


class ProductListCreateView(generics.ListCreateAPIView):
    serializer_class = ProductSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    search_fields = ['name', 'item_code', 'internal_reference', 'description', 'manufacturer']
    idempotency_ttl = 600
    idempotency_lock_ttl = 300

    def list(self, request, *args, **kwargs):
        tenant_id = getattr(request.user.active_tenant, 'id', request.user.id)
        if not tenant_id:
            return super().list(request, *args, **kwargs)

        # Build deterministic query key from request params
        query_dict = request.query_params.dict()
        sorted_params = sorted(query_dict.items())
        params_str = urllib.parse.urlencode(sorted_params)

        version = get_tenant_catalog_version(tenant_id)
        cache_key = f'inventory:tenant:{tenant_id}:v{version}:products_list:{hashlib.sha256(params_str.encode("utf-8")).hexdigest()}'

        cached_result = cache.get(cache_key)
        if cached_result is not None:
            return Response(cached_result)

        response = super().list(request, *args, **kwargs)
        if response.status_code == 200:
            cache.set(cache_key, response.data, timeout=300)

        return response

    def get_queryset(self):
        qs = Product.objects.select_related('meta').filter(created_by=self.request.user.active_tenant)

        include_archived = str(self.request.query_params.get('include_archived', '')).lower() in ('true', '1')
        is_active_param = self.request.query_params.get('is_active')

        if is_active_param is not None:
            if str(is_active_param).lower() in ('true', '1'):
                qs = qs.filter(is_active=True)
            elif str(is_active_param).lower() in ('false', '0'):
                qs = qs.filter(is_active=False)
        elif not include_archived:
            qs = qs.filter(is_active=True)

        manufacturer = self.request.query_params.get('manufacturer')
        if manufacturer and str(manufacturer).strip():
            qs = qs.filter(manufacturer__iexact=str(manufacturer).strip())

        ordering = self.request.query_params.get('ordering')
        if ordering:
            if ordering in ['status', '-status']:
                from django.db.models import Case, When, Value, IntegerField
                qs = qs.annotate(
                    status_order=Case(
                        When(stock__lt=0, then=Value(1)),
                        When(stock=0, then=Value(2)),
                        When(low_stock_alert__gt=0, stock__gt=0, stock__lte=F('low_stock_alert'), then=Value(3)),
                        default=Value(4),
                        output_field=IntegerField(),
                    )
                )
                if ordering == 'status':
                    return qs.order_by('status_order', 'stock', 'name')
                else:
                    return qs.order_by('-status_order', '-stock', 'name')

            field_map = {
                'current_stock': 'stock',
                '-current_stock': '-stock',
                'unit_price': 'price',
                '-unit_price': '-price',
                'cost_price': 'price',
                '-cost_price': '-price',
            }
            order_field = field_map.get(ordering, ordering)
            valid_fields = [
                'name', '-name',
                'stock', '-stock',
                'sale_price', '-sale_price',
                'price', '-price',
                'created_at', '-created_at',
                'updated_at', '-updated_at',
                'item_code', '-item_code'
            ]
            if order_field in valid_fields:
                return qs.order_by(order_field)

        return qs.order_by('name')

    def _get_idempotency_key(self, request):
        explicit_key = str(request.headers.get('x-idempotency-key', '')).strip()
        if explicit_key:
            return explicit_key

        tenant_id = getattr(request.user.active_tenant, 'id', request.user.id)
        payload = _normalize_idempotency_payload(request.data)
        raw_key = f'inventory:product:create:{tenant_id}:{request.user.id}:{payload}'
        return hashlib.sha256(raw_key.encode('utf-8')).hexdigest()

    def _get_cached_product(self, cache_key):
        product_id = cache.get(cache_key)
        if not product_id:
            return None

        return Product.objects.select_related('meta').filter(
            id=product_id,
            created_by=self.request.user.active_tenant,
        ).first()

    def create(self, request, *args, **kwargs):
        idempotency_key = self._get_idempotency_key(request)
        tenant_id = getattr(request.user.active_tenant, 'id', request.user.id)
        cache_key = f'inventory:product:create:tenant:{tenant_id}:{idempotency_key}'
        lock_key = f'{cache_key}:lock'
        result_key = f'{cache_key}:result'

        cached_product = self._get_cached_product(result_key)
        if cached_product is not None:
            serializer = self.get_serializer(cached_product)
            return Response(serializer.data, status=status.HTTP_200_OK)

        acquired = cache.add(lock_key, request.user.id, timeout=self.idempotency_lock_ttl)
        if not acquired:
            cached_product = self._get_cached_product(result_key)
            if cached_product is not None:
                serializer = self.get_serializer(cached_product)
                return Response(serializer.data, status=status.HTTP_200_OK)

            return Response(
                {'detail': 'Product creation is already in progress. Please retry once the first request completes.'},
                status=status.HTTP_409_CONFLICT,
            )

        try:
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            self.perform_create(serializer)

            cache.set(result_key, str(serializer.instance.id), timeout=self.idempotency_ttl)
            headers = self.get_success_headers(serializer.data)
            return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)
        finally:
            cache.delete(lock_key)

    def perform_create(self, serializer):
        tenant = self.request.user.active_tenant
        serializer.save(created_by=tenant)
        tenant_id = getattr(tenant, 'id', self.request.user.id)
        invalidate_tenant_catalog(tenant_id)

class ProductDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = ProductSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False): return Product.objects.none()
        return Product.objects.select_related('meta').filter(created_by=self.request.user.active_tenant)

    def destroy(self, request, *args, **kwargs):
        from django.db.models.deletion import ProtectedError
        from django.db import transaction
        instance = self.get_object()
        tenant_id = getattr(request.user.active_tenant, 'id', request.user.id)
        try:
            with transaction.atomic():
                self.perform_destroy(instance)
                invalidate_tenant_catalog(tenant_id)
                return Response(status=status.HTTP_204_NO_CONTENT)
        except ProtectedError:
            # Gracefully soft-delete/archive if linked to historical records
            instance.is_active = False
            instance.save(update_fields=['is_active'])
            invalidate_tenant_catalog(tenant_id)
            return Response(
                {
                    "success": True,
                    "archived": True,
                    "message": f"'{instance.name}' is linked to historical records and has been archived.",
                    "product_id": str(instance.id),
                    "is_active": False,
                },
                status=status.HTTP_200_OK,
            )

    def perform_update(self, serializer):
        serializer.save()
        tenant_id = getattr(self.request.user.active_tenant, 'id', self.request.user.id)
        invalidate_tenant_catalog(tenant_id)

    def perform_destroy(self, instance):
        instance.delete()
        tenant_id = getattr(self.request.user.active_tenant, 'id', self.request.user.id)
        invalidate_tenant_catalog(tenant_id)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        if not serializer.is_valid():
            print("==== PRODUCT UPDATE VALIDATION ERROR ====")
            print(serializer.errors)
            print("=========================================")
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        self.perform_update(serializer)

        if getattr(instance, '_prefetched_objects_cache', None):
            # If 'prefetch_related' has been applied to a queryset, we need to
            # forcibly invalidate the prefetch cache on the instance.
            instance._prefetched_objects_cache = {}

        return Response(serializer.data)

class ProductBatchListView(generics.ListAPIView):
    serializer_class = ProductBatchSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        tenant = getattr(self.request.user, 'active_tenant', self.request.user)
        return ProductBatch.objects.select_related('product', 'product__meta').filter(product__created_by=tenant)

class WarehouseListCreateView(generics.ListCreateAPIView):
    serializer_class = WarehouseSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        from django.db.models import DecimalField, Sum, Value
        from django.db.models.functions import Coalesce
        return (
            Warehouse.objects
            .filter(created_by=self.request.user.active_tenant)
            .annotate(
                total_quantity=Coalesce(
                    Sum('stock_points__quantity'),
                    Value(0, output_field=DecimalField(max_digits=15, decimal_places=3)),
                )
            )
            .order_by('name', 'id')
        )

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user.active_tenant)


# Feature 2: Multi-Store / Godown — Detail/Update/Delete
class WarehouseDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = WarehouseSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False): return Warehouse.objects.none()
        return Warehouse.objects.filter(created_by=self.request.user.active_tenant)

    def destroy(self, request, *args, **kwargs):
        from django.db.models import Q
        wh = self.get_object()
        has_stock = StockPoint.objects.filter(warehouse=wh).exclude(quantity=0).exists()
        has_transfers = StockTransfer.objects.filter(
            Q(source_warehouse=wh) | Q(destination_warehouse=wh)
        ).exists()
        if has_stock or has_transfers:
            reasons = []
            if has_stock:
                reasons.append("non-zero stock balances")
            if has_transfers:
                reasons.append("stock transfer history")
            return Response(
                {
                    'error': (
                        f"Cannot delete warehouse '{wh.name}' because it has "
                        + " and ".join(reasons)
                        + ". Archive it instead with a reason."
                    ),
                    'can_archive': True,
                },
                status=status.HTTP_409_CONFLICT,
            )
        return super().destroy(request, *args, **kwargs)


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def warehouse_archive(request, pk):
    """Archive (deactivate) a warehouse with an auditable reason."""
    from django.shortcuts import get_object_or_404
    from django.utils import timezone
    tenant = request.user.active_tenant
    wh = get_object_or_404(Warehouse, pk=pk, created_by=tenant)
    reason = (request.data.get('reason') or '').strip()
    if not reason:
        return Response({'error': 'Archive reason is required.'}, status=status.HTTP_400_BAD_REQUEST)
    wh.is_active = False
    wh.archived_at = timezone.now()
    wh.archive_reason = reason
    wh.save(update_fields=['is_active', 'archived_at', 'archive_reason'])
    try:
        from audit_log.models import AuditLog
        AuditLog.objects.create(
            tenant=tenant,
            user=request.user,
            user_email=getattr(request.user, 'email', '') or '',
            action='ARCHIVE',
            model_name='Warehouse',
            object_id=str(wh.id),
            object_repr=wh.name,
            changes={'is_active': {'before': True, 'after': False}, 'reason': reason},
        )
    except Exception:
        pass
    return Response(WarehouseSerializer(wh, context={'request': request}).data)


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def warehouse_restore(request, pk):
    """Restore an archived warehouse to active status."""
    from django.shortcuts import get_object_or_404
    tenant = request.user.active_tenant
    wh = get_object_or_404(Warehouse, pk=pk, created_by=tenant)
    wh.is_active = True
    wh.archived_at = None
    wh.save(update_fields=['is_active', 'archived_at'])
    try:
        from audit_log.models import AuditLog
        AuditLog.objects.create(
            tenant=tenant,
            user=request.user,
            user_email=getattr(request.user, 'email', '') or '',
            action='UPDATE',
            model_name='Warehouse',
            object_id=str(wh.id),
            object_repr=wh.name,
            changes={'is_active': {'before': False, 'after': True}, 'event': 'RESTORE'},
        )
    except Exception:
        pass
    return Response(WarehouseSerializer(wh, context={'request': request}).data)


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def stock_point_list(request):
    """
    List stock points (inventory levels per batch per warehouse)
    Optional filters: ?product=UUID & ?warehouse=UUID
    """
    queryset = StockPoint.objects.select_related('batch__product', 'warehouse').all()
    
    # Filter by user's warehouses
    user_warehouses = Warehouse.objects.filter(created_by=request.user.active_tenant)
    queryset = queryset.filter(warehouse__in=user_warehouses)
    
    product_id = request.query_params.get('product')
    if product_id:
        queryset = queryset.filter(batch__product__id=product_id)
        
    warehouse_id = request.query_params.get('warehouse')
    if warehouse_id:
        queryset = queryset.filter(warehouse__id=warehouse_id)
        
    serializer = StockPointSerializer(queryset, many=True)
    return Response(serializer.data)

class StockPointListView(generics.ListAPIView):
    # Assuming StockPointDetailSerializer is intended, otherwise StockPointSerializer
    serializer_class = StockPointSerializer # Changed to StockPointSerializer as StockPointDetailSerializer is not defined
    permission_classes = [permissions.IsAuthenticated] # Corrected IsAuthenticated import

    def get_queryset(self):
        # Corrected the incomplete line and added user filtering
        user_warehouses = Warehouse.objects.filter(created_by=self.request.user.active_tenant)
        return StockPoint.objects.select_related('batch', 'warehouse', 'batch__product').filter(warehouse__in=user_warehouses)

class StockTransferListCreateView(generics.ListCreateAPIView):
    serializer_class = StockTransferSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return (
            StockTransfer.objects
            .filter(created_by=self.request.user.active_tenant)
            .select_related('source_warehouse', 'destination_warehouse')
            .prefetch_related('items__product', 'items__batch')
            .order_by('-transfer_date')
        )

@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def stock_transfer_challan(request, pk):
    """UAT P1 #15: printable Rule 55(2) delivery challan (HTML)."""
    from django.http import HttpResponse
    from django.shortcuts import get_object_or_404
    from .transfer_service import render_challan_html
    tr = get_object_or_404(StockTransfer.objects.select_related('source_warehouse', 'destination_warehouse',
                                                                'created_by'),
                           pk=pk, created_by=request.user.active_tenant)
    return HttpResponse(render_challan_html(tr), content_type='text/html; charset=utf-8')


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def stock_transfer_preview(request):
    """UAT P1 #15: value + warnings + intra/inter-state classification BEFORE saving (no writes)."""
    from .transfer_service import TransferError, classify_transfer, transfer_warnings, validate_transfer
    tenant = request.user.active_tenant
    wh = {w.pk: w for w in Warehouse.objects.filter(created_by=tenant)}
    try:
        import uuid as _uuid
        src = wh.get(_uuid.UUID(str(request.data.get('source_warehouse'))))
        dst = wh.get(_uuid.UUID(str(request.data.get('destination_warehouse'))))
        lines = []
        for it in request.data.get('items') or []:
            product = Product.objects.get(pk=it.get('product'), created_by=tenant)
            batch = ProductBatch.objects.filter(pk=it.get('batch'), product=product).first() if it.get('batch') else None
            if batch is None:
                if getattr(getattr(product, 'meta', None), 'track_batches', False):
                    return Response({'items': [f'{product.name}: explicit batch selection is required.']}, status=400)
                batch = ProductBatch.objects.filter(product=product).order_by('created_at').first()
            if batch is None:
                return Response({'items': [f'{product.name}: no stock at the source location.']}, status=400)
            lines.append((product, batch, to_qty(it.get('quantity') or 0)))
    except (ValueError, TypeError, Product.DoesNotExist):
        return Response({'error': 'Choose locations, products and quantities.'}, status=400)
    try:
        total, _ = validate_transfer(tenant, src, dst, lines)
    except TransferError as exc:
        return Response({'items': exc.errors}, status=400)
    return Response({
        'total_value': str(total),
        'warnings': transfer_warnings(total),
        'classification': classify_transfer(tenant, src, dst),
    })


class StockTransferDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = StockTransferSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False): return StockTransfer.objects.none()
        return StockTransfer.objects.filter(created_by=self.request.user.active_tenant)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.status in ('completed', 'reversed'):
            return Response(
                {'error': 'Completed or reversed stock transfers cannot be deleted because stock and accounting journals are already posted. Use reverse instead.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def stock_transfer_reverse(request, pk):
    """Reverse a completed stock transfer atomically with reason and contra GL."""
    from .transfer_service import TransferError, reverse_transfer
    tenant = request.user.active_tenant
    reason = (request.data.get('reason') or '').strip()
    try:
        transfer = reverse_transfer(pk, request.user, tenant, reason)
    except LookupError:
        return Response({'error': 'Stock transfer not found.'}, status=status.HTTP_404_NOT_FOUND)
    except TransferError as exc:
        msg = exc.errors[0] if exc.errors else 'Could not reverse transfer.'
        code = status.HTTP_409_CONFLICT if 'Cannot reverse:' in msg else status.HTTP_400_BAD_REQUEST
        return Response({'error': msg, 'errors': exc.errors}, status=code)
    return Response(StockTransferSerializer(transfer, context={'request': request}).data)

@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def batch_list(request):
    """
    List product batches with stock points and parent/quality metadata.
    Optional filters: ?product=UUID &search=name_or_batch
    """
    from django.db.models import DecimalField, Q, Sum, Value
    from django.db.models.functions import Coalesce
    queryset = (
        ProductBatch.objects
        .filter(product__created_by=request.user.active_tenant)
        .select_related('product', 'product__meta', 'parent_batch')
        .prefetch_related('stock_points__warehouse')
        .annotate(
            total_stock=Coalesce(
                Sum('stock_points__quantity'),
                Value(0, output_field=DecimalField(max_digits=15, decimal_places=3)),
            )
        )
        .order_by('-created_at')
    )
    
    product_id = request.query_params.get('product')
    if product_id:
        queryset = queryset.filter(product__id=product_id)

    search = (request.query_params.get('search') or '').strip()
    if search:
        queryset = queryset.filter(Q(product__name__icontains=search) | Q(batch_number__icontains=search))

    from cenvoras.pagination import StandardResultsSetPagination
    paginator = StandardResultsSetPagination()
    page = paginator.paginate_queryset(queryset, request)
    if page is not None:
        serializer = ProductBatchSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)
        
    serializer = ProductBatchSerializer(queryset, many=True)
    return Response(serializer.data)


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def download_product_csv_template(request):
    """
    Download a CSV template for bulk product upload.
    The header is generated from Product model fields.
    """
    headers = _product_template_fields()
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="product_bulk_template.csv"'

    writer = csv.writer(response)
    writer.writerow(headers)
    # Add one sample row for quick guidance in spreadsheet tools.
    sample = ['' for _ in headers]
    if 'item_code' in headers:
        sample[headers.index('item_code')] = 'PRD-001'
    if 'unit' in headers:
        sample[headers.index('unit')] = 'pcs'
    if 'conversion_factor' in headers:
        sample[headers.index('conversion_factor')] = '1'
    writer.writerow(sample)

    return response


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def bulk_upload_products(request):
    """
    Bulk create products from a CSV file.
    Decodes CSV and stores in shared Redis cache, then dispatches background Celery job.
    Expected file form key: file
    """
    import uuid
    uploaded_file = request.FILES.get('file')
    if not uploaded_file:
        return Response({'error': 'CSV file is required using form key "file".'}, status=status.HTTP_400_BAD_REQUEST)

    file_name = (uploaded_file.name or '').lower()
    if file_name.endswith(('.xlsx', '.xls')):
        return Response(
            {'error': 'Excel files (.xlsx / .xls) are not supported. Please save your file as CSV before importing.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    if not file_name.endswith('.csv'):
        return Response(
            {'error': 'Only CSV files are supported. Please save your file as CSV before importing.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    # Hard limit for bulk upload: 10MB
    if uploaded_file.size and uploaded_file.size > (10 * 1024 * 1024):
        return Response({'error': 'CSV file too large. Maximum allowed size is 10MB.'}, status=status.HTTP_400_BAD_REQUEST)

    from inventory.tasks import process_bulk_upload_csv

    try:
        raw_bytes = uploaded_file.read()
        # Check for binary zip header (common to .xlsx/.docx) or null characters
        if raw_bytes.startswith(b'PK\x03\x04') or b'\x00' in raw_bytes[:1024]:
            return Response(
                {'error': 'The uploaded file appears to be an Excel (.xlsx / .xls) or binary file. Please save your file as CSV before importing.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        csv_content = _decode_csv_bytes(raw_bytes)
        if not csv_content.strip():
            return Response({'error': 'CSV file is empty.'}, status=status.HTTP_400_BAD_REQUEST)
    except UnicodeDecodeError:
        return Response(
            {'error': 'Unable to decode CSV. Supported encodings: UTF-8, UTF-16, Windows-1252, Latin-1. Please save your file as standard CSV (UTF-8) before importing.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except Exception as e:
        return Response({'error': f'Unable to process CSV file: {str(e)}'}, status=status.HTTP_400_BAD_REQUEST)

    tenant = getattr(request.user, 'active_tenant', request.user)
    task_id = str(uuid.uuid4())
    cache_key = f"bulk_upload_csv_payload_{task_id}"
    try:
        cache.set(cache_key, csv_content, timeout=1800)  # 30 minutes TTL
        cache.set(f"task_owner:{task_id}", str(tenant.id), timeout=86400)
    except Exception as e:
        logger.warning(f"Failed to cache CSV in Redis: {e}")

    try:
        task = process_bulk_upload_csv.apply_async(
            args=[cache_key, str(tenant.id)],
            task_id=task_id
        )
        return Response(
            {
                'success': True,
                'message': 'Bulk upload task started. Your products will be imported asynchronously in the background.',
                'task_id': task.id,
                'status_url': f'/api/inventory/products/csv-jobs/{task.id}/',
                'created_count': 0,
                'failed_count': 0,
            },
            status=status.HTTP_202_ACCEPTED,
        )
    except Exception as e:
        # Fallback to direct synchronous execution if Celery broker is unavailable
        logger.warning(f"Celery dispatch failed: {e}. Executing synchronously.")
        try:
            result = process_bulk_upload_csv(csv_content, str(request.user.id))
            return Response(
                {
                    'success': True,
                    'message': 'Bulk upload completed successfully.',
                    'task_id': None,
                    'created_count': result.get('created_count', 0),
                    'updated_count': result.get('updated_count', 0),
                    'skipped_count': result.get('skipped_count', 0),
                    'failed_count': result.get('failed_count', 0),
                    'total_rows': result.get('total_rows', 0),
                    'errors': result.get('errors', []),
                },
                status=status.HTTP_200_OK,
            )
        except Exception as exc:
            logger.error(f"Synchronous bulk upload failed: {exc}", exc_info=True)
            return Response(
                {'error': f'Bulk upload failed: {str(exc)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def inventory_csv_job_status(request, task_id):
    """
    Returns progress and status for an ongoing inventory CSV bulk upload task.
    """
    tenant = getattr(request.user, 'active_tenant', request.user)
    owner = cache.get(f"task_owner:{task_id}")
    if owner is None or str(owner) != str(tenant.id):
        return Response({'error': 'Task not found.'}, status=status.HTTP_404_NOT_FOUND)
    task = AsyncResult(task_id)
    payload = {
        'task_id': task_id,
        'state': task.state,
        'ready': task.ready(),
        'percent': 0,
        'current': 0,
        'total': 0,
        'created_count': 0,
        'updated_count': 0,
        'skipped_count': 0,
        'failed_count': 0,
        'errors': [],
    }

    if task.state == 'PROGRESS':
        info = task.info or {}
        payload.update(info)
        payload['percent'] = min(99, max(0, int(info.get('percent', 0))))
    elif task.state == 'SUCCESS':
        result = task.result or {}
        payload['result'] = result
        payload['percent'] = 100
        created = result.get('created_count', 0)
        updated = result.get('updated_count', 0)
        skipped = result.get('skipped_count', 0)
        failed = result.get('failed_count', 0)
        total = result.get('total_rows', 0)
        payload['created_count'] = created
        payload['updated_count'] = updated
        payload['skipped_count'] = skipped
        payload['failed_count'] = failed
        payload['total'] = total or (created + updated + skipped + failed)
        payload['current'] = payload['total']
        payload['errors'] = result.get('errors', [])
        # Include detailed per-row results from task result or cache fallback
        details = result.get('details')
        if not details:
            try:
                details = cache.get(f"bulk_upload_results_{task_id}")
            except Exception:
                details = None
        if details:
            payload['details'] = details
    elif task.state == 'FAILURE':
        payload['percent'] = 100
        payload['error'] = str(task.result)
    else:
        # PENDING / STARTED
        payload['percent'] = 0
        payload['message'] = 'Task is queued, waiting for worker...'

    return Response(payload)


# =============================================================================
# Feature 19: Expiry Stock Report
# =============================================================================
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def expiry_report(request):
    """
    Batches expiring within N days (default 90).
    ?days=90 — configurable window.
    Returns batches with stock > 0 that expire within the window.
    """
    days = int(request.query_params.get('days', 90))
    tenant = getattr(request.user, 'active_tenant', request.user)
    cache_key = tenant_cache_key('inventory', tenant.id, 'expiry-report', f'days-{days}')

    def build_report():
        from zoneinfo import ZoneInfo
        from decimal import Decimal
        today = timezone.now().astimezone(ZoneInfo('Asia/Kolkata')).date()
        cutoff = today + timedelta(days=days)

        batches = ProductBatch.objects.filter(
            product__created_by=tenant,
            expiry_date__isnull=False,
            expiry_date__lte=cutoff,
            is_active=True,
        ).select_related('product').annotate(
            total_stock=Coalesce(Sum('stock_points__quantity'), Value(Decimal('0')), output_field=DecimalField(max_digits=15, decimal_places=3))
        ).order_by('expiry_date')

        results = []
        for batch in batches:
            total_qty = batch.total_stock or 0
            # Fallback: single-batch product with cached stock but no StockPoints yet
            if total_qty <= 0:
                sibling_count = batch.product.batches.filter(is_active=True).count()
                if sibling_count == 1 and (batch.product.stock or 0) > 0:
                    total_qty = to_qty(batch.product.stock)
                else:
                    continue
            days_left = (batch.expiry_date - today).days
            unit_price = (
                Decimal(str(batch.mrp or 0))
                or Decimal(str(batch.sale_price or 0))
                or Decimal(str(batch.cost_price or 0))
                or Decimal(str(batch.product.sale_price or 0))
                or Decimal(str(batch.product.price or 0))
            )
            value = unit_price * Decimal(str(total_qty))
            results.append({
                'batch_id': str(batch.id),
                'product_name': batch.product.name,
                'batch_number': batch.batch_number,
                'expiry_date': batch.expiry_date,
                'days_until_expiry': days_left,
                'status': 'expired' if days_left < 0 else ('critical' if days_left <= 30 else 'warning'),
                'quantity': total_qty,
                'mrp': float(unit_price),
                'value': float(value),
            })

        return {
            'count': len(results),
            'days_window': days,
            'total_value_at_risk': sum(r['value'] for r in results),
            'results': results,
        }

    # Short TTL so newly received/expiring batches appear promptly
    return Response(cache_get_or_set(cache_key, 60, build_report))


# =============================================================================
# Feature 27: Shortage Management Report
# =============================================================================
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def shortage_report(request):
    """
    Products where current stock < low_stock_alert threshold.
    """
    products = Product.objects.filter(
        created_by=request.user.active_tenant,
        low_stock_alert__gt=0,
    ).order_by('stock')

    results = []
    for p in products:
        if p.stock < p.low_stock_alert:
            deficit = p.low_stock_alert - p.stock
            results.append({
                'product_id': str(p.id),
                'product_name': p.name,
                'current_stock': p.stock,
                'alert_threshold': p.low_stock_alert,
                'deficit': deficit,
                'unit': p.unit,
                'severity': 'critical' if p.stock == 0 else ('high' if deficit > p.low_stock_alert * 0.5 else 'medium'),
            })

    return Response({
        'count': len(results),
        'critical_count': sum(1 for r in results if r['severity'] == 'critical'),
        'results': results,
    })


# =============================================================================
# Feature 25: Batch Split
# =============================================================================
@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def batch_split(request):
    """
    Split a batch into two atomically with date/policy validation and audit logging.
    Body: { "batch_id": "uuid", "new_batch_number": "B001-1", "split_quantity": 50, ... }
    """
    from decimal import InvalidOperation
    from django.db import transaction
    from django.utils.dateparse import parse_date

    tenant = request.user.active_tenant
    batch_id = request.data.get('batch_id')
    new_batch_number = (request.data.get('new_batch_number') or '').strip()
    raw_split_qty = request.data.get('split_quantity', 0)
    try:
        split_qty = to_qty(raw_split_qty)
    except (TypeError, ValueError, InvalidOperation):
        return Response({'error': 'split_quantity must be a valid integer.'}, status=status.HTTP_400_BAD_REQUEST)

    manufacturing_date = request.data.get('manufacturing_date') or None
    expiry_date = request.data.get('expiry_date') or None
    notes = request.data.get('notes')
    reason = (request.data.get('reason') or '').strip()
    quality_status = request.data.get('quality_status')
    warehouse_id = request.data.get('warehouse_id') or None

    if not batch_id or not new_batch_number or split_qty <= 0:
        return Response({'error': 'batch_id, new_batch_number, and split_quantity (>0) are required.'},
                        status=status.HTTP_400_BAD_REQUEST)

    if quality_status and quality_status not in ('released', 'quarantine'):
        return Response({'error': "quality_status must be 'released' or 'quarantine'."},
                        status=status.HTTP_400_BAD_REQUEST)

    parsed_mfg = parse_date(str(manufacturing_date)) if manufacturing_date else None
    parsed_exp = parse_date(str(expiry_date)) if expiry_date else None
    if manufacturing_date and parsed_mfg is None:
        return Response({'error': 'Invalid manufacturing_date format (expected YYYY-MM-DD).'},
                        status=status.HTTP_400_BAD_REQUEST)
    if expiry_date and parsed_exp is None:
        return Response({'error': 'Invalid expiry_date format (expected YYYY-MM-DD).'},
                        status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        try:
            original = ProductBatch.objects.select_related('product', 'product__meta').get(
                id=batch_id, product__created_by=tenant
            )
        except ProductBatch.DoesNotExist:
            return Response({'error': 'Batch not found.'}, status=status.HTTP_404_NOT_FOUND)

        if ProductBatch.objects.filter(product=original.product, batch_number__iexact=new_batch_number).exists():
            return Response(
                {'error': f"Batch number '{new_batch_number}' already exists for {original.product.name}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        effective_mfg = parsed_mfg if parsed_mfg is not None else original.manufacturing_date
        effective_exp = parsed_exp if parsed_exp is not None else original.expiry_date

        meta = getattr(original.product, 'meta', None)
        if getattr(meta, 'require_batch_dates', False) and (not effective_mfg or not effective_exp):
            return Response(
                {'error': f"{original.product.name} requires both manufacturing_date and expiry_date."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if effective_mfg and effective_exp and effective_exp < effective_mfg:
            return Response(
                {'error': 'Expiry date cannot be earlier than manufacturing date.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        sp_qs = original.stock_points.select_for_update().filter(quantity__gt=0)
        if warehouse_id:
            sp_qs = sp_qs.filter(warehouse_id=warehouse_id)

        total_stock = sp_qs.aggregate(total=Sum('quantity'))['total'] or 0
        if split_qty >= total_stock:
            return Response({'error': f'Split quantity ({split_qty}) must be less than total stock ({total_stock}).'},
                            status=status.HTTP_400_BAD_REQUEST)

        new_batch = ProductBatch.objects.create(
            product=original.product,
            batch_number=new_batch_number,
            expiry_date=effective_exp,
            manufacturing_date=effective_mfg,
            notes=notes if notes else original.notes,
            mrp=original.mrp,
            cost_price=original.cost_price,
            sale_price=original.sale_price,
            rate_a=original.rate_a,
            rate_b=original.rate_b,
            rate_c=original.rate_c,
            parent_batch=original,
            quality_status=quality_status or original.quality_status,
            split_reason=reason,
        )

        remaining = split_qty
        for sp in sp_qs.order_by('-quantity'):
            if remaining <= 0:
                break
            take = min(to_qty(sp.quantity), remaining)
            sp.quantity = to_qty(sp.quantity) - take
            sp.save(update_fields=['quantity', 'last_updated'])
            StockPoint.objects.create(warehouse=sp.warehouse, batch=new_batch, quantity=take)
            remaining -= take

        try:
            from audit_log.models import AuditLog
            AuditLog.objects.create(
                tenant=tenant,
                user=request.user,
                user_email=getattr(request.user, 'email', '') or '',
                action='SPLIT',
                model_name='ProductBatch',
                object_id=str(new_batch.id),
                object_repr=f"{original.product.name}: {original.batch_number} -> {new_batch.batch_number}",
                changes={
                    'source_batch': original.batch_number,
                    'new_batch': new_batch.batch_number,
                    'split_quantity': str(split_qty),
                    'source_remaining_total': str(to_qty(total_stock) - split_qty),
                    'quality_status': new_batch.quality_status,
                    'reason': reason,
                },
            )
        except Exception:
            pass

    return Response({
        'message': f'Split {split_qty} units from {original.batch_number} into {new_batch_number}.',
        'original_batch': str(original.id),
        'new_batch': str(new_batch.id),
        'new_batch_number': new_batch.batch_number,
        'quality_status': new_batch.quality_status,
    }, status=status.HTTP_201_CREATED)


# ── Price Lists ────────────────────────────────────────────────

class PriceListListCreateView(generics.ListCreateAPIView):
    serializer_class = PriceListSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return PriceList.objects.filter(created_by=self.request.user.active_tenant).order_by('-created_at')


class PriceListDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = PriceListSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False): return PriceList.objects.none()
        return PriceList.objects.filter(created_by=self.request.user.active_tenant)


# ── Schemes ────────────────────────────────────────────────────

class SchemeListCreateView(generics.ListCreateAPIView):
    serializer_class = SchemeSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        tenant = getattr(self.request.user, 'active_tenant', self.request.user)
        qs = Scheme.objects.filter(created_by=tenant).order_by('-start_date')
        
        is_active = self.request.query_params.get('is_active')
        if is_active is not None:
            if is_active.lower() in ['true', '1']:
                qs = qs.filter(is_active=True)
            elif is_active.lower() in ['false', '0']:
                qs = qs.filter(is_active=False)

        active_only = self.request.query_params.get('active_only')
        if active_only and active_only.lower() in ['true', '1']:
            today = timezone.now().date()
            qs = qs.filter(is_active=True, start_date__lte=today, end_date__gte=today)

        product = self.request.query_params.get('product')
        if product:
            qs = qs.filter(product_id=product)

        return qs


class SchemeDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = SchemeSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False): return Scheme.objects.none()
        return Scheme.objects.filter(created_by=self.request.user.active_tenant)


# =============================================================================
# Feature: Warranty Tracking Report
# =============================================================================
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def warranty_report(request):
    """
    Returns all sold products that have a warranty.
    Shows warranty start date (= invoice date), warranty end date,
    and a human-readable countdown like "2 years 10 months 5 days left".
    """
    from billing.models import SalesInvoice, SalesInvoiceItem
    from dateutil.relativedelta import relativedelta

    today = timezone.now().date()
    search = request.query_params.get('search', '').strip().lower()
    tenant = getattr(request.user, 'active_tenant', request.user)
    cache_key = tenant_cache_key('inventory', tenant.id, 'warranty-report', search or 'all')

    def build_report():
        # Find all sales invoice items where the product has a warranty > 0
        items = SalesInvoiceItem.objects.filter(
            sales_invoice__created_by=tenant,
            product__warranty_months__gt=0,
        ).select_related('sales_invoice__customer', 'product').order_by('-sales_invoice__invoice_date')

        results = []
        for item in items:
            warranty_months = item.product.warranty_months
            start_date = item.sales_invoice.invoice_date
            end_date = start_date + relativedelta(months=warranty_months)

            delta = relativedelta(end_date, today)

            if end_date < today:
                countdown = "Expired"
                status = "expired"
                days_left = (end_date - today).days
            else:
                days_left = (end_date - today).days
                parts = []
                if delta.years > 0:
                    parts.append(f"{delta.years} year{'s' if delta.years > 1 else ''}")
                if delta.months > 0:
                    parts.append(f"{delta.months} month{'s' if delta.months > 1 else ''}")
                if delta.days > 0:
                    parts.append(f"{delta.days} day{'s' if delta.days > 1 else ''}")
                countdown = " ".join(parts) + " left" if parts else "Expiring today"

                if days_left <= 30:
                    status = "critical"
                elif days_left <= 90:
                    status = "warning"
                else:
                    status = "active"

            record = {
                'invoice_id': str(item.sales_invoice.id),
                'invoice_number': item.sales_invoice.invoice_number,
                'invoice_date': start_date,
                'customer_name': item.sales_invoice.customer_name or (item.sales_invoice.customer.name if item.sales_invoice.customer else 'N/A'),
                'product_id': str(item.product.id),
                'product_name': item.product.name,
                'quantity': item.quantity,
                'warranty_months': warranty_months,
                'warranty_start': start_date,
                'warranty_end': end_date,
                'days_left': days_left,
                'countdown': countdown,
                'status': status,
            }

            if search:
                invoice_number = str(record['invoice_number']).lower()
                customer_name = str(record['customer_name']).lower()
                if search not in invoice_number and search not in customer_name:
                    continue

            results.append(record)

        # Stats
        active_count = sum(1 for r in results if r['status'] == 'active')
        warning_count = sum(1 for r in results if r['status'] == 'warning')
        critical_count = sum(1 for r in results if r['status'] == 'critical')
        expired_count = sum(1 for r in results if r['status'] == 'expired')

        return {
            'count': len(results),
            'active_count': active_count,
            'warning_count': warning_count,
            'critical_count': critical_count,
            'expired_count': expired_count,
            'results': results,
        }

    return Response(cache_get_or_set(cache_key, CACHE_TTL_MEDIUM, build_report))


# =============================================================================
# Feature: Expiry Dashboard Summary (for dashboard card)
# =============================================================================
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def expiry_dashboard_summary(request):
    """
    Returns a summary for the dashboard card:
    - Count of batches expiring within N days (default 30, configurable via ?days=N)
    - Total value at risk
    Used by the "Expiring Soon" card on the Dashboard.
    """
    from zoneinfo import ZoneInfo
    from decimal import Decimal
    today = timezone.now().astimezone(ZoneInfo('Asia/Kolkata')).date()
    days = int(request.query_params.get('days', 30))
    tenant = getattr(request.user, 'active_tenant', request.user)
    cache_key = tenant_cache_key('inventory', tenant.id, 'expiry-summary', f'days-{days}')

    def build_summary():
        cutoff = today + timedelta(days=days)

        batches = ProductBatch.objects.filter(
            product__created_by=tenant,
            expiry_date__isnull=False,
            expiry_date__lte=cutoff,
            is_active=True,
        ).select_related('product').annotate(
            total_stock=Coalesce(Sum('stock_points__quantity'), Value(Decimal('0')), output_field=DecimalField(max_digits=15, decimal_places=3))
        )

        count = 0
        total_value = 0
        items = []
        for batch in batches:
            total_qty = batch.total_stock or 0
            if total_qty <= 0:
                sibling_count = batch.product.batches.filter(is_active=True).count()
                if sibling_count == 1 and (batch.product.stock or 0) > 0:
                    total_qty = to_qty(batch.product.stock)
                else:
                    continue
            days_left = (batch.expiry_date - today).days
            unit_price = (
                Decimal(str(batch.mrp or 0))
                or Decimal(str(batch.sale_price or 0))
                or Decimal(str(batch.cost_price or 0))
                or Decimal(str(batch.product.sale_price or 0))
                or Decimal(str(batch.product.price or 0))
            )
            value = float(unit_price * Decimal(str(total_qty)))
            count += 1
            total_value += value
            items.append({
                'batch_id': str(batch.id),
                'product_name': batch.product.name,
                'batch_number': batch.batch_number,
                'expiry_date': batch.expiry_date,
                'days_left': days_left,
                'status': 'expired' if days_left < 0 else ('critical' if days_left <= 7 else 'warning'),
                'quantity': total_qty,
                'value': value,
            })

        # Sort by days_left ascending (most urgent first)
        items.sort(key=lambda x: x['days_left'])

        return {
            'count': count,
            'total_value': round(total_value, 2),
            'items': items,
        }

    return Response(cache_get_or_set(cache_key, CACHE_TTL_MEDIUM, build_summary))


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def manufacturer_list(request):
    """Return distinct manufacturer names across all tenant products."""
    tenant = getattr(request.user, 'active_tenant', request.user)
    manufacturers = (
        Product.objects
        .filter(created_by=tenant)
        .exclude(manufacturer__isnull=True)
        .exclude(manufacturer='')
        .values_list('manufacturer', flat=True)
        .distinct()
        .order_by('manufacturer')
    )
    clean = sorted(list({str(m).strip() for m in manufacturers if m and str(m).strip()}))
    return Response(clean)


from .bulk_delete import bulk_delete_products, bulk_restore_products, restore_product


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def stock_transfer_eway_bill(request, pk):
    """Generate E-Way Bill / e-Way Challan for a StockTransfer via PeriOneGateway."""
    tenant = getattr(request.user, 'active_tenant', request.user)
    from integration.perione.compliance_service import ConflictError, generate_eway_bill_for_document
    from integration.perione.client import PeriOneAPIError
    from integration.perione.validators import PreFlightValidationError
    from integration.perione.views import _serialize_ewb

    try:
        ewb, created = generate_eway_bill_for_document(
            tenant,
            transfer_id=str(pk),
            transport=request.data,
            idempotency_key=request.headers.get('Idempotency-Key', ''),
        )
        return Response(
            {**_serialize_ewb(ewb), 'idempotent_replay': not created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )
    except StockTransfer.DoesNotExist:
        return Response({'error': 'Stock transfer not found.'}, status=404)
    except PreFlightValidationError as exc:
        return Response({'error': exc.errors[0]['message'] if exc.errors else 'Validation failed.', 'errors': exc.errors}, status=422)
    except ConflictError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)
    except PeriOneAPIError as exc:
        return Response({'error': exc.message}, status=exc.status_code or 502)

