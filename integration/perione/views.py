"""Production REST API views for PeriOne E-Way Bill, e-Way Challan & e-Invoice."""
import base64
import hashlib
import json
import uuid
from datetime import datetime
from html import escape

from django.db.models import F, Q
from django.http import HttpResponse
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from billing.models import PurchaseBill, SalesInvoice
from billing.models_returns import CreditNote, DebitNote
from billing.models_sidecar import DeliveryChallan, EInvoice, EWayBill
from inventory.models import StockTransfer

from .client import PeriOneAPIError
from .compliance_service import (
    ConflictError,
    OptimisticLockError,
    _get_tenant,
    _load_document,
    cancel_einvoice,
    cancel_eway_bill,
    clear_demo_records,
    extend_eway_bill_validity,
    generate_edi_for_invoice,
    generate_einvoice_for_invoice,
    generate_eway_bill_for_document,
    save_eway_bill_draft,
    update_eway_bill_part_b,
)
from .gateway import PeriOneGateway, PeriOneQuotaExceededError
from .models import TenantPeriOneConfig
from .validators import PreFlightValidationError


def _req_id(request) -> str:
    return request.headers.get('X-Request-Id') or uuid.uuid4().hex[:16]


def _finalize(resp: Response, request_id: str, extra_headers: dict | None = None) -> Response:
    resp['Cache-Control'] = 'no-store'
    resp['X-Request-Id'] = request_id
    for k, v in (extra_headers or {}).items():
        resp[k] = v
    return resp


def _error(request_id: str, errors: list[dict], http_status: int, retry_after: int | None = None) -> Response:
    resp = Response({'data': None, 'errors': errors}, status=http_status)
    extra = {'Retry-After': str(retry_after)} if retry_after else None
    return _finalize(resp, request_id, extra)


def _serialize_ewb(ewb: EWayBill) -> dict:
    return {
        'id': str(ewb.id),
        'eway_bill_number': ewb.eway_bill_number,
        'doc_type': ewb.doc_type,
        'source_document_number': ewb.source_document_number,
        'invoice_id': str(ewb.invoice_id) if ewb.invoice_id else None,
        'delivery_challan_id': str(ewb.delivery_challan_id) if ewb.delivery_challan_id else None,
        'stock_transfer_id': str(ewb.stock_transfer_id) if ewb.stock_transfer_id else None,
        'credit_note_id': str(ewb.credit_note_id) if ewb.credit_note_id else None,
        'debit_note_id': str(ewb.debit_note_id) if ewb.debit_note_id else None,
        'purchase_bill_id': str(ewb.purchase_bill_id) if ewb.purchase_bill_id else None,
        'vehicle_number': ewb.vehicle_number,
        'vehicle_type': ewb.vehicle_type,
        'trans_mode': ewb.trans_mode,
        'transporter_name': ewb.transporter_name,
        'transporter_id': ewb.transporter_id,
        'trans_doc_no': ewb.trans_doc_no,
        'trans_doc_date': ewb.trans_doc_date,
        'distance_km': ewb.distance_km,
        'sub_supply_type': ewb.sub_supply_type,
        'from_pincode': ewb.from_pincode,
        'to_pincode': ewb.to_pincode,
        'last_error': ewb.last_error,
        'is_demo': ewb.is_demo,
        'status': ewb.status,
        'version': ewb.version,
        'generated_at': ewb.generated_at,
        'valid_until': ewb.valid_until,
        'cancelled_at': ewb.cancelled_at,
        'cancel_reason': ewb.cancel_reason,
        'created_at': ewb.created_at,
    }


def _serialize_einvoice(einv: EInvoice) -> dict:
    return {
        'id': str(einv.id),
        'invoice_id': str(einv.invoice_id),
        'irn': einv.irn,
        'ack_number': einv.ack_number,
        'ack_date': einv.ack_date,
        'qr_code_data': einv.qr_code_data,
        'last_error': einv.last_error,
        'is_demo': einv.is_demo,
        'status': einv.status,
        'version': einv.version,
        'cancelled_at': einv.cancelled_at,
        'cancel_reason': einv.cancel_reason,
    }


def _serialize_config(cfg: TenantPeriOneConfig, demo_ewb_count: int = 0, demo_einv_count: int = 0) -> dict:
    return {
        'mode': cfg.mode,
        'platform_mode': PeriOneGateway.platform_mode(),
        'gstin': cfg.gstin,
        'nic_username': cfg.nic_username,
        'has_live_nic_auth': cfg.has_live_nic_auth,
        'has_byok_eway': cfg.has_byok_eway,
        'has_byok_einv': cfg.has_byok_einv,
        'ewaybill_enabled': cfg.ewaybill_enabled,
        'einvoice_enabled': cfg.einvoice_enabled,
        'auto_generate_on_confirm': cfg.auto_generate_on_confirm,
        'ewb_threshold': float(cfg.ewb_threshold),
        'monthly_quota': cfg.monthly_quota,
        'used_credits': cfg.used_credits,
        'version': cfg.version,
        'demo_counts': {
            'eway_bills': demo_ewb_count,
            'einvoices': demo_einv_count,
        },
    }


@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated])
def perione_config_view(request):
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    gw = PeriOneGateway(tenant, request_id=rid)
    cfg = gw.get_or_create_config()

    if request.method == 'GET':
        demo_ewb_count = EWayBill.objects.filter(created_by=tenant, is_demo=True).count()
        demo_einv_count = EInvoice.objects.filter(created_by=tenant, is_demo=True).count()
        etag = f'"cfg-v{cfg.version}-{demo_ewb_count}-{demo_einv_count}"'
        if request.headers.get('If-None-Match') == etag:
            return _finalize(Response(status=status.HTTP_304_NOT_MODIFIED), rid, {'ETag': etag})
        return _finalize(
            Response(_serialize_config(cfg, demo_ewb_count, demo_einv_count)),
            rid,
            {'ETag': etag},
        )

    expected_version = request.data.get('version')
    if expected_version is not None and int(expected_version) != cfg.version:
        return _error(
            rid,
            [{'code': 'OPTIMISTIC_LOCK', 'field': 'version', 'message': 'Configuration was modified in another session. Refresh and retry.'}],
            status.HTTP_409_CONFLICT,
        )

    mode = request.data.get('mode', cfg.mode)
    if mode not in ('sandbox', 'live'):
        return _error(rid, [{'code': 'INVALID_MODE', 'field': 'mode', 'message': 'mode must be "sandbox" or "live".'}], 400)

    updates = {
        'mode': mode,
        'gstin': str(request.data.get('gstin', cfg.gstin) or '').strip().upper(),
        'nic_username': str(request.data.get('nic_username', cfg.nic_username) or '').strip(),
        'ewaybill_enabled': bool(request.data.get('ewaybill_enabled', cfg.ewaybill_enabled)),
        'einvoice_enabled': bool(request.data.get('einvoice_enabled', cfg.einvoice_enabled)),
        'auto_generate_on_confirm': bool(request.data.get('auto_generate_on_confirm', cfg.auto_generate_on_confirm)),
        'ewb_threshold': request.data.get('ewb_threshold', cfg.ewb_threshold),
        'version': F('version') + 1,
    }
    if 'nic_password' in request.data:
        cfg.set_nic_password(str(request.data.get('nic_password') or ''))
        updates['_nic_password'] = cfg._nic_password
    if request.data.get('byok_eway_client_id') and request.data.get('byok_eway_client_secret'):
        cfg.set_byok_eway_credentials(request.data['byok_eway_client_id'], request.data['byok_eway_client_secret'])
        updates['_byok_eway_client_id'] = cfg._byok_eway_client_id
        updates['_byok_eway_client_secret'] = cfg._byok_eway_client_secret
    if request.data.get('byok_einv_client_id') and request.data.get('byok_einv_client_secret'):
        cfg.set_byok_einv_credentials(request.data['byok_einv_client_id'], request.data['byok_einv_client_secret'])
        updates['_byok_einv_client_id'] = cfg._byok_einv_client_id
        updates['_byok_einv_client_secret'] = cfg._byok_einv_client_secret

    updated = TenantPeriOneConfig.objects.filter(pk=cfg.pk, version=cfg.version).update(**updates)
    if not updated:
        return _error(rid, [{'code': 'OPTIMISTIC_LOCK', 'field': 'version', 'message': 'Concurrent update detected.'}], status.HTTP_409_CONFLICT)

    cfg.refresh_from_db()
    return _finalize(Response(_serialize_config(cfg)), rid)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def test_connection_view(request):
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    res = PeriOneGateway(tenant, request_id=rid).test_connection()
    return _finalize(Response(res), rid)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def document_compliance_status_view(request):
    """Fetch active EWB, e-Invoice & real master-data defaults for inline <CompliancePanel />."""
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    doc_type = (request.query_params.get('doc_type') or '').upper()
    doc_id = request.query_params.get('doc_id') or ''
    if doc_type not in ('INV', 'CHL', 'TRF', 'CRN', 'DBN', 'PB') or not doc_id:
        return _error(rid, [{'code': 'INVALID_PARAMS', 'field': '', 'message': 'doc_type (INV|CHL|TRF|CRN|DBN|PB) and doc_id are required.'}], 400)

    try:
        doc = _load_document(tenant, doc_type, doc_id)
    except (
        SalesInvoice.DoesNotExist,
        DeliveryChallan.DoesNotExist,
        StockTransfer.DoesNotExist,
        CreditNote.DoesNotExist,
        DebitNote.DoesNotExist,
        PurchaseBill.DoesNotExist,
    ):
        return _error(rid, [{'code': 'NOT_FOUND', 'field': '', 'message': 'Source document not found.'}], 404)

    gw = PeriOneGateway(tenant, request_id=rid)
    cfg = gw.get_or_create_config()
    if doc_type == 'INV':
        ewb = EWayBill.objects.filter(created_by=tenant, invoice_id=doc_id).order_by('-created_at').first()
        einv = EInvoice.objects.filter(created_by=tenant, invoice_id=doc_id).order_by('-created_at').first()
        defaults = {
            'from_pincode': getattr(tenant, 'pincode', '') or '',
            'to_pincode': getattr(getattr(doc, 'customer', None), 'pincode', '') or '',
            'total_amount': float(getattr(doc, 'total_amount', 0) or 0),
            'is_b2b': bool(getattr(getattr(doc, 'customer', None), 'gstin', '')),
            'doc_number': doc.invoice_number,
        }
    elif doc_type == 'CHL':
        ewb = EWayBill.objects.filter(created_by=tenant, delivery_challan_id=doc_id).order_by('-created_at').first()
        einv = None
        defaults = {
            'from_pincode': getattr(tenant, 'pincode', '') or '',
            'to_pincode': getattr(getattr(doc, 'customer', None), 'pincode', '') or '',
            'total_amount': float(getattr(doc, 'total_amount', 0) or 0),
            'is_b2b': False,
            'doc_number': doc.challan_number,
        }
    elif doc_type == 'CRN':
        ewb = EWayBill.objects.filter(created_by=tenant, credit_note_id=doc_id).order_by('-created_at').first()
        einv = EInvoice.objects.filter(created_by=tenant, credit_note_id=doc_id).order_by('-created_at').first()
        defaults = {
            'from_pincode': getattr(getattr(doc, 'customer', None), 'pincode', '') or '',
            'to_pincode': getattr(getattr(doc, 'warehouse', None), 'pincode', '') or getattr(tenant, 'pincode', '') or '',
            'total_amount': float(getattr(doc, 'total_amount', 0) or 0),
            'is_b2b': bool(getattr(getattr(doc, 'customer', None), 'gstin', '')),
            'doc_number': doc.credit_note_number,
        }
    elif doc_type == 'DBN':
        ewb = EWayBill.objects.filter(created_by=tenant, debit_note_id=doc_id).order_by('-created_at').first()
        einv = EInvoice.objects.filter(created_by=tenant, debit_note_id=doc_id).order_by('-created_at').first()
        defaults = {
            'from_pincode': getattr(getattr(doc, 'warehouse', None), 'pincode', '') or getattr(tenant, 'pincode', '') or '',
            'to_pincode': '',
            'total_amount': float(getattr(doc, 'total_amount', 0) or 0),
            'is_b2b': bool(getattr(doc, 'vendor_gstin', '')),
            'doc_number': doc.debit_note_number,
        }
    elif doc_type == 'PB':
        ewb = EWayBill.objects.filter(created_by=tenant, purchase_bill_id=doc_id).order_by('-created_at').first()
        einv = None
        defaults = {
            'from_pincode': getattr(getattr(doc, 'vendor', None), 'pincode', '') or '',
            'to_pincode': getattr(getattr(doc, 'warehouse', None), 'pincode', '') or getattr(tenant, 'pincode', '') or '',
            'total_amount': float(getattr(doc, 'total_amount', 0) or 0),
            'is_b2b': False,
            'doc_number': getattr(doc, 'bill_number', '') or str(doc_id)[:16],
        }
    else:
        ewb = EWayBill.objects.filter(created_by=tenant, stock_transfer_id=doc_id).order_by('-created_at').first()
        einv = None
        defaults = {
            'from_pincode': getattr(getattr(doc, 'source_warehouse', None), 'pincode', '') or getattr(tenant, 'pincode', '') or '',
            'to_pincode': getattr(getattr(doc, 'destination_warehouse', None), 'pincode', '') or '',
            'total_amount': float(getattr(doc, 'total_value', 0) or 0),
            'is_b2b': False,
            'doc_number': str(getattr(doc, 'transfer_number', '') or doc_id)[:16],
        }

    ewb_required = defaults['total_amount'] >= float(cfg.ewb_threshold or 50000)
    return _finalize(Response({
        'mode': cfg.mode,
        'ewb_threshold': float(cfg.ewb_threshold or 50000),
        'ewb_required': ewb_required,
        'defaults': defaults,
        'eway_bill': _serialize_ewb(ewb) if ewb else None,
        'einvoice': _serialize_einvoice(einv) if einv else None,
    }), rid)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_eway_bills(request):
    """Keyset/cursor-paginated E-Way Bill Register (O(1) B-Tree scan, zero N+1)."""
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    try:
        limit = min(100, max(1, int(request.query_params.get('limit', 25))))
    except ValueError:
        limit = 25

    qs = EWayBill.objects.filter(created_by=tenant).select_related(
        'invoice', 'delivery_challan', 'stock_transfer'
    )
    is_demo = request.query_params.get('is_demo')
    if is_demo in ('true', '1', 'false', '0'):
        qs = qs.filter(is_demo=is_demo in ('true', '1'))
    ewb_status = request.query_params.get('status')
    if ewb_status:
        qs = qs.filter(status=ewb_status)
    doc_type = request.query_params.get('doc_type')
    if doc_type:
        qs = qs.filter(doc_type=doc_type.upper())
    search = (request.query_params.get('search') or '').strip()
    if search:
        qs = qs.filter(
            Q(eway_bill_number__icontains=search)
            | Q(vehicle_number__icontains=search)
            | Q(invoice__invoice_number__icontains=search)
            | Q(delivery_challan__challan_number__icontains=search)
        )

    cursor = request.query_params.get('cursor')
    if cursor:
        try:
            decoded = json.loads(base64.b64decode(cursor.encode()).decode())
            c_ts = datetime.fromisoformat(decoded['created_at'])
            c_id = decoded['id']
            qs = qs.filter(Q(created_at__lt=c_ts) | (Q(created_at=c_ts) & Q(id__lt=c_id)))
        except Exception:
            return _error(rid, [{'code': 'INVALID_CURSOR', 'field': 'cursor', 'message': 'Invalid pagination cursor.'}], 400)

    rows = list(qs.order_by('-created_at', '-id')[: limit + 1])
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = base64.b64encode(
            json.dumps({'created_at': last.created_at.isoformat(), 'id': str(last.id)}).encode()
        ).decode()

    return _finalize(Response({
        'results': [_serialize_ewb(e) for e in page],
        'next_cursor': next_cursor,
        'has_more': has_more,
    }), rid)


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def save_eway_bill_draft_view(request):
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    try:
        ewb = save_eway_bill_draft(
            tenant,
            invoice_id=request.data.get('invoice_id'),
            challan_id=request.data.get('challan_id') or request.data.get('delivery_challan_id'),
            transfer_id=request.data.get('transfer_id') or request.data.get('stock_transfer_id'),
            credit_note_id=request.data.get('credit_note_id'),
            debit_note_id=request.data.get('debit_note_id'),
            purchase_bill_id=request.data.get('purchase_bill_id'),
            data=request.data,
            expected_version=request.data.get('version'),
        )
        return _finalize(Response(_serialize_ewb(ewb)), rid)
    except (
        SalesInvoice.DoesNotExist,
        DeliveryChallan.DoesNotExist,
        StockTransfer.DoesNotExist,
        CreditNote.DoesNotExist,
        DebitNote.DoesNotExist,
        PurchaseBill.DoesNotExist,
    ):
        return _error(rid, [{'code': 'NOT_FOUND', 'field': '', 'message': 'Source document not found.'}], 404)
    except (OptimisticLockError, ConflictError) as exc:
        return _error(rid, [{'code': 'CONFLICT', 'field': '', 'message': str(exc)}], status.HTTP_409_CONFLICT)
    except ValueError as exc:
        return _error(rid, [{'code': 'INVALID_REQUEST', 'field': '', 'message': str(exc)}], 400)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def generate_eway_bill_view(request):
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    try:
        ewb, created = generate_eway_bill_for_document(
            tenant,
            invoice_id=request.data.get('invoice_id'),
            challan_id=request.data.get('challan_id') or request.data.get('delivery_challan_id'),
            transfer_id=request.data.get('transfer_id') or request.data.get('stock_transfer_id'),
            credit_note_id=request.data.get('credit_note_id'),
            debit_note_id=request.data.get('debit_note_id'),
            purchase_bill_id=request.data.get('purchase_bill_id'),
            transport=request.data,
            idempotency_key=request.headers.get('Idempotency-Key', ''),
            request_id=rid,
        )
        return _finalize(
            Response(
                {**_serialize_ewb(ewb), 'idempotent_replay': not created},
                status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
            ),
            rid,
            {'X-Idempotent-Replay': 'false' if created else 'true'},
        )
    except (
        SalesInvoice.DoesNotExist,
        DeliveryChallan.DoesNotExist,
        StockTransfer.DoesNotExist,
        CreditNote.DoesNotExist,
        DebitNote.DoesNotExist,
        PurchaseBill.DoesNotExist,
    ):
        return _error(rid, [{'code': 'NOT_FOUND', 'field': '', 'message': 'Source document not found.'}], 404)
    except PreFlightValidationError as exc:
        return _error(rid, exc.errors, 422)
    except ConflictError as exc:
        return _error(rid, [{'code': 'CONFLICT', 'field': '', 'message': str(exc)}], status.HTTP_409_CONFLICT)
    except ValueError as exc:
        return _error(rid, [{'code': 'INVALID_REQUEST', 'field': '', 'message': str(exc)}], 400)
    except PeriOneQuotaExceededError as exc:
        return _error(rid, exc.errors, 429)
    except PeriOneAPIError as exc:
        return _error(rid, exc.errors, exc.status_code, retry_after=exc.retry_after)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def generate_edi_view(request, pk):
    """Odoo-style 1-click IRN + e-Way Bill for a SalesInvoice."""
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    try:
        res = generate_edi_for_invoice(
            tenant,
            str(pk),
            transport=request.data,
            idempotency_key=request.headers.get('Idempotency-Key', ''),
            request_id=rid,
        )
        return _finalize(Response({
            'einvoice': _serialize_einvoice(res['einvoice']) if res['einvoice'] else None,
            'eway_bill': _serialize_ewb(res['eway_bill']) if res['eway_bill'] else None,
        }, status=status.HTTP_201_CREATED), rid)
    except SalesInvoice.DoesNotExist:
        return _error(rid, [{'code': 'NOT_FOUND', 'field': '', 'message': 'Invoice not found.'}], 404)
    except PreFlightValidationError as exc:
        return _error(rid, exc.errors, 422)
    except ConflictError as exc:
        return _error(rid, [{'code': 'CONFLICT', 'field': '', 'message': str(exc)}], status.HTTP_409_CONFLICT)
    except PeriOneAPIError as exc:
        return _error(rid, exc.errors, exc.status_code, retry_after=exc.retry_after)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def update_eway_bill_part_b_view(request, pk):
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    try:
        ewb = update_eway_bill_part_b(tenant, pk, request.data, expected_version=request.data.get('version'), request_id=rid)
        return _finalize(Response(_serialize_ewb(ewb)), rid)
    except EWayBill.DoesNotExist:
        return _error(rid, [{'code': 'NOT_FOUND', 'field': '', 'message': 'E-Way Bill not found.'}], 404)
    except OptimisticLockError as exc:
        return _error(rid, [{'code': 'OPTIMISTIC_LOCK', 'field': 'version', 'message': str(exc)}], status.HTTP_409_CONFLICT)
    except PeriOneAPIError as exc:
        return _error(rid, exc.errors, exc.status_code, retry_after=exc.retry_after)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def extend_eway_bill_view(request, pk):
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    try:
        ewb = extend_eway_bill_validity(tenant, pk, request.data, expected_version=request.data.get('version'), request_id=rid)
        return _finalize(Response(_serialize_ewb(ewb)), rid)
    except EWayBill.DoesNotExist:
        return _error(rid, [{'code': 'NOT_FOUND', 'field': '', 'message': 'E-Way Bill not found.'}], 404)
    except OptimisticLockError as exc:
        return _error(rid, [{'code': 'OPTIMISTIC_LOCK', 'field': 'version', 'message': str(exc)}], status.HTTP_409_CONFLICT)
    except PeriOneAPIError as exc:
        return _error(rid, exc.errors, exc.status_code, retry_after=exc.retry_after)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def cancel_eway_bill_view(request, pk):
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    try:
        ewb = cancel_eway_bill(tenant, pk, request.data, expected_version=request.data.get('version'), request_id=rid)
        return _finalize(Response(_serialize_ewb(ewb)), rid)
    except EWayBill.DoesNotExist:
        return _error(rid, [{'code': 'NOT_FOUND', 'field': '', 'message': 'E-Way Bill not found.'}], 404)
    except OptimisticLockError as exc:
        return _error(rid, [{'code': 'OPTIMISTIC_LOCK', 'field': 'version', 'message': str(exc)}], status.HTTP_409_CONFLICT)
    except PeriOneAPIError as exc:
        return _error(rid, exc.errors, exc.status_code, retry_after=exc.retry_after)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def eway_bill_pdf_view(request, pk):
    tenant = _get_tenant(request.user)
    try:
        ewb = EWayBill.objects.select_related('invoice', 'delivery_challan', 'stock_transfer').get(
            pk=pk, created_by=tenant
        )
    except EWayBill.DoesNotExist:
        return Response({'error': 'E-Way Bill not found.'}, status=404)

    watermark = (
        '<div style="position:fixed;top:38%;left:8%;right:8%;text-align:center;'
        'transform:rotate(-28deg);font-size:42px;font-weight:800;color:rgba(220,38,38,0.14);'
        'border:4px dashed rgba(220,38,38,0.22);padding:16px;pointer-events:none;z-index:10;">'
        'SANDBOX / NOT FOR TRANSIT</div>'
        if ewb.is_demo else ''
    )
    badge = (
        '<span style="background:#fef3c7;color:#92400e;border:1px solid #f59e0b;'
        'padding:4px 10px;border-radius:999px;font-size:12px;font-weight:700;">SANDBOX</span>'
        if ewb.is_demo
        else '<span style="background:#dcfce7;color:#166534;padding:4px 10px;border-radius:999px;font-size:12px;font-weight:700;">LIVE</span>'
    )
    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>e-Way Bill {escape(ewb.eway_bill_number)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; padding: 32px; color: #0f172a; }}
  .card {{ max-width: 720px; margin: 0 auto; border: 1px solid #cbd5e1; border-radius: 12px; padding: 24px; position: relative; }}
  .row {{ display: flex; justify-content: space-between; padding: 8px 0; border-bottom: 1px solid #e2e8f0; }}
  .label {{ color: #64748b; font-size: 13px; }}
  .val {{ font-weight: 600; font-size: 14px; }}
  @media print {{ .no-print {{ display: none; }} }}
</style></head>
<body>{watermark}<div class="card">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;">
    <div><h2 style="margin:0;">e-Way Bill Slip</h2><div style="color:#64748b;font-size:13px;">Cenvora Compliance</div></div>{badge}
  </div>
  <div class="row"><span class="label">e-Way Bill No.</span><span class="val">{escape(ewb.eway_bill_number or 'Draft')}</span></div>
  <div class="row"><span class="label">Document</span><span class="val">{escape(ewb.doc_type)} / {escape(ewb.source_document_number)}</span></div>
  <div class="row"><span class="label">From → To Pincode</span><span class="val">{escape(ewb.from_pincode or '—')} → {escape(ewb.to_pincode or '—')}</span></div>
  <div class="row"><span class="label">Vehicle No.</span><span class="val">{escape(ewb.vehicle_number or 'Part-A Only')}</span></div>
  <div class="row"><span class="label">Transporter</span><span class="val">{escape(ewb.transporter_name or '—')} ({escape(ewb.transporter_id or '—')})</span></div>
  <div class="row"><span class="label">Distance</span><span class="val">{ewb.distance_km} km</span></div>
  <div class="row"><span class="label">Valid Until</span><span class="val">{escape(str(ewb.valid_until or '—'))}</span></div>
  <div class="no-print" style="margin-top:20px;text-align:right;">
    <button onclick="window.print()" style="padding:8px 16px;background:#0f172a;color:#fff;border:0;border-radius:8px;cursor:pointer;">Print / Save PDF</button>
  </div>
</div></body></html>"""
    resp = HttpResponse(html, content_type='text/html; charset=utf-8')
    resp['Cache-Control'] = 'no-store'
    return resp


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def generate_einvoice_view(request):
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    invoice_id = request.data.get('invoice_id')
    if not invoice_id:
        return _error(rid, [{'code': 'REQUIRED', 'field': 'invoice_id', 'message': 'invoice_id is required.'}], 400)
    try:
        einv, created = generate_einvoice_for_invoice(
            tenant,
            invoice_id,
            idempotency_key=request.headers.get('Idempotency-Key', ''),
            request_id=rid,
            from_pincode=str(request.data.get('from_pincode') or ''),
            to_pincode=str(request.data.get('to_pincode') or ''),
        )
        return _finalize(
            Response({**_serialize_einvoice(einv), 'idempotent_replay': not created}, status=status.HTTP_201_CREATED if created else 200),
            rid,
            {'X-Idempotent-Replay': 'false' if created else 'true'},
        )
    except SalesInvoice.DoesNotExist:
        return _error(rid, [{'code': 'NOT_FOUND', 'field': '', 'message': 'Invoice not found.'}], 404)
    except PreFlightValidationError as exc:
        return _error(rid, exc.errors, 422)
    except ConflictError as exc:
        return _error(rid, [{'code': 'CONFLICT', 'field': '', 'message': str(exc)}], status.HTTP_409_CONFLICT)
    except PeriOneQuotaExceededError as exc:
        return _error(rid, exc.errors, 429)
    except PeriOneAPIError as exc:
        return _error(rid, exc.errors, exc.status_code, retry_after=exc.retry_after)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def cancel_einvoice_view(request, pk):
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    try:
        einv = cancel_einvoice(tenant, pk, request.data, expected_version=request.data.get('version'), request_id=rid)
        return _finalize(Response(_serialize_einvoice(einv)), rid)
    except EInvoice.DoesNotExist:
        return _error(rid, [{'code': 'NOT_FOUND', 'field': '', 'message': 'e-Invoice not found.'}], 404)
    except OptimisticLockError as exc:
        return _error(rid, [{'code': 'OPTIMISTIC_LOCK', 'field': 'version', 'message': str(exc)}], status.HTTP_409_CONFLICT)
    except PeriOneAPIError as exc:
        return _error(rid, exc.errors, exc.status_code, retry_after=exc.retry_after)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def clear_demo_records_view(request):
    rid = _req_id(request)
    tenant = _get_tenant(request.user)
    counts = clear_demo_records(tenant)
    return _finalize(Response({'cleared': counts, 'message': 'All Sandbox records removed.'}), rid)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def lookup_gstin_view(request):
    rid = _req_id(request)
    gstin = (request.query_params.get('gstin') or '').strip().upper()
    if len(gstin) != 15:
        return _error(rid, [{'code': 'INVALID_GSTIN', 'field': 'gstin', 'message': 'Valid 15-character GSTIN is required.'}], 400)
    tenant = _get_tenant(request.user)
    try:
        return _finalize(Response(PeriOneGateway(tenant, request_id=rid).get_gstin_details(gstin)), rid)
    except PeriOneAPIError as exc:
        return _error(rid, exc.errors, exc.status_code, retry_after=exc.retry_after)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def lookup_hsn_view(request):
    rid = _req_id(request)
    hsn = (request.query_params.get('hsn') or '').strip()
    if not hsn.isdigit() or len(hsn) < 4:
        return _error(rid, [{'code': 'INVALID_HSN', 'field': 'hsn', 'message': 'Valid HSN code (at least 4 digits) is required.'}], 400)
    tenant = _get_tenant(request.user)
    try:
        return _finalize(Response(PeriOneGateway(tenant, request_id=rid).get_hsn_details(hsn)), rid)
    except PeriOneAPIError as exc:
        return _error(rid, exc.errors, exc.status_code, retry_after=exc.retry_after)
