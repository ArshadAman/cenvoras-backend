"""REST API views for PeriOne E-Way Bill, e-Way Challan, e-Invoice & Sandbox Demo Mode."""
from html import escape

from django.db.models import F
from django.http import HttpResponse
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from billing.models import SalesInvoice
from billing.models_sidecar import DeliveryChallan, EInvoice, EWayBill
from inventory.models import StockTransfer

from .client import PeriOneAPIError
from .compliance_service import (
    OptimisticLockError,
    _get_tenant,
    cancel_einvoice,
    cancel_eway_bill,
    clear_demo_records,
    extend_eway_bill_validity,
    generate_einvoice_for_invoice,
    generate_eway_bill_for_document,
    run_sample_walkthrough,
    update_eway_bill_part_b,
)
from .gateway import PeriOneGateway, PeriOneQuotaExceededError
from .models import TenantPeriOneConfig


def _serialize_ewb(ewb: EWayBill) -> dict:
    return {
        'id': str(ewb.id),
        'eway_bill_number': ewb.eway_bill_number,
        'doc_type': ewb.doc_type,
        'source_document_number': ewb.source_document_number,
        'invoice_id': str(ewb.invoice_id) if ewb.invoice_id else None,
        'delivery_challan_id': str(ewb.delivery_challan_id) if ewb.delivery_challan_id else None,
        'stock_transfer_id': str(ewb.stock_transfer_id) if ewb.stock_transfer_id else None,
        'vehicle_number': ewb.vehicle_number,
        'vehicle_type': ewb.vehicle_type,
        'trans_mode': ewb.trans_mode,
        'transporter_name': ewb.transporter_name,
        'transporter_id': ewb.transporter_id,
        'distance_km': ewb.distance_km,
        'is_demo': ewb.is_demo,
        'status': ewb.status,
        'version': ewb.version,
        'generated_at': ewb.generated_at,
        'valid_until': ewb.valid_until,
        'cancelled_at': ewb.cancelled_at,
        'cancel_reason': ewb.cancel_reason,
    }


def _serialize_einvoice(einv: EInvoice) -> dict:
    return {
        'id': str(einv.id),
        'invoice_id': str(einv.invoice_id),
        'irn': einv.irn,
        'ack_number': einv.ack_number,
        'ack_date': einv.ack_date,
        'qr_code_data': einv.qr_code_data,
        'is_demo': einv.is_demo,
        'status': einv.status,
        'version': einv.version,
        'cancelled_at': einv.cancelled_at,
        'cancel_reason': einv.cancel_reason,
    }


@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated])
def perione_config_view(request):
    tenant = _get_tenant(request.user)
    gw = PeriOneGateway(tenant)
    cfg = gw.get_or_create_config()

    if request.method == 'GET':
        demo_ewb_count = EWayBill.objects.filter(created_by=tenant, is_demo=True).count()
        demo_einv_count = EInvoice.objects.filter(created_by=tenant, is_demo=True).count()
        return Response({
            'mode': cfg.mode,
            'gstin': cfg.gstin,
            'nic_username': cfg.nic_username,
            'has_live_nic_auth': cfg.has_live_nic_auth,
            'has_byok_eway': cfg.has_byok_eway,
            'has_byok_einv': cfg.has_byok_einv,
            'monthly_quota': cfg.monthly_quota,
            'used_credits': cfg.used_credits,
            'version': cfg.version,
            'demo_counts': {
                'eway_bills': demo_ewb_count,
                'einvoices': demo_einv_count,
            },
        })

    expected_version = request.data.get('version')
    if expected_version is not None and int(expected_version) != cfg.version:
        return Response(
            {'error': 'Configuration was modified by another session. Refresh and retry.'},
            status=status.HTTP_409_CONFLICT,
        )

    mode = request.data.get('mode', cfg.mode)
    if mode not in ('sandbox', 'live'):
        return Response({'error': 'mode must be "sandbox" or "live"'}, status=400)

    gstin = str(request.data.get('gstin', cfg.gstin) or '').strip().upper()
    nic_username = str(request.data.get('nic_username', cfg.nic_username) or '').strip()

    updates = {
        'mode': mode,
        'gstin': gstin,
        'nic_username': nic_username,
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
        return Response({'error': 'Concurrent configuration update detected.'}, status=status.HTTP_409_CONFLICT)

    cfg.refresh_from_db()
    return Response({
        'mode': cfg.mode,
        'gstin': cfg.gstin,
        'nic_username': cfg.nic_username,
        'has_live_nic_auth': cfg.has_live_nic_auth,
        'has_byok_eway': cfg.has_byok_eway,
        'has_byok_einv': cfg.has_byok_einv,
        'version': cfg.version,
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_eway_bills(request):
    tenant = _get_tenant(request.user)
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

    return Response([_serialize_ewb(e) for e in qs[:100]])


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def generate_eway_bill_view(request):
    tenant = _get_tenant(request.user)
    try:
        ewb, created = generate_eway_bill_for_document(
            tenant,
            invoice_id=request.data.get('invoice_id'),
            challan_id=request.data.get('challan_id') or request.data.get('delivery_challan_id'),
            transfer_id=request.data.get('transfer_id') or request.data.get('stock_transfer_id'),
            transport=request.data,
            idempotency_key=request.headers.get('Idempotency-Key', ''),
        )
        return Response(
            {
                **_serialize_ewb(ewb),
                'idempotent_replay': not created,
                'message': (
                    'SANDBOX DEMO E-Way Bill generated (not valid for transit).'
                    if ewb.is_demo
                    else 'E-Way Bill generated successfully.'
                ),
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )
    except (SalesInvoice.DoesNotExist, DeliveryChallan.DoesNotExist, StockTransfer.DoesNotExist):
        return Response({'error': 'Source document not found.'}, status=404)
    except ValueError as exc:
        return Response({'error': str(exc)}, status=400)
    except PeriOneQuotaExceededError as exc:
        return Response({'error': exc.message}, status=402)
    except PeriOneAPIError as exc:
        return Response({'error': exc.message}, status=exc.status_code or 502)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def update_eway_bill_part_b_view(request, pk):
    tenant = _get_tenant(request.user)
    try:
        ewb = update_eway_bill_part_b(tenant, pk, request.data, expected_version=request.data.get('version'))
        return Response(_serialize_ewb(ewb))
    except EWayBill.DoesNotExist:
        return Response({'error': 'E-Way Bill not found.'}, status=404)
    except OptimisticLockError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)
    except PeriOneAPIError as exc:
        return Response({'error': exc.message}, status=exc.status_code or 400)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def extend_eway_bill_view(request, pk):
    tenant = _get_tenant(request.user)
    try:
        ewb = extend_eway_bill_validity(tenant, pk, request.data, expected_version=request.data.get('version'))
        return Response(_serialize_ewb(ewb))
    except EWayBill.DoesNotExist:
        return Response({'error': 'E-Way Bill not found.'}, status=404)
    except OptimisticLockError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)
    except PeriOneAPIError as exc:
        return Response({'error': exc.message}, status=exc.status_code or 400)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def cancel_eway_bill_view(request, pk):
    tenant = _get_tenant(request.user)
    try:
        ewb = cancel_eway_bill(tenant, pk, request.data, expected_version=request.data.get('version'))
        return Response(_serialize_ewb(ewb))
    except EWayBill.DoesNotExist:
        return Response({'error': 'E-Way Bill not found.'}, status=404)
    except OptimisticLockError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)
    except PeriOneAPIError as exc:
        return Response({'error': exc.message}, status=exc.status_code or 400)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def eway_bill_pdf_view(request, pk):
    """Printable E-Way Bill slip with SANDBOX / DEMO watermark when is_demo=True."""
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
        'SANDBOX / DEMO — NOT FOR TRANSIT</div>'
        if ewb.is_demo
        else ''
    )
    badge = (
        '<span style="background:#fef3c7;color:#92400e;border:1px solid #f59e0b;'
        'padding:4px 10px;border-radius:999px;font-size:12px;font-weight:700;">'
        'SANDBOX DEMO</span>'
        if ewb.is_demo
        else '<span style="background:#dcfce7;color:#166534;padding:4px 10px;border-radius:999px;font-size:12px;font-weight:700;">LIVE</span>'
    )
    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>E-Way Bill {escape(ewb.eway_bill_number)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; padding: 32px; color: #0f172a; }}
  .card {{ max-width: 720px; margin: 0 auto; border: 1px solid #cbd5e1; border-radius: 12px; padding: 24px; position: relative; }}
  .row {{ display: flex; justify-content: space-between; padding: 8px 0; border-bottom: 1px solid #e2e8f0; }}
  .label {{ color: #64748b; font-size: 13px; }}
  .val {{ font-weight: 600; font-size: 14px; }}
  @media print {{ .no-print {{ display: none; }} }}
</style></head>
<body>
{watermark}
<div class="card">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;">
    <div>
      <h2 style="margin:0;">e-Way Bill Slip</h2>
      <div style="color:#64748b;font-size:13px;">Generated via Cenvora + PeriOne</div>
    </div>
    {badge}
  </div>
  <div class="row"><span class="label">e-Way Bill No.</span><span class="val">{escape(ewb.eway_bill_number)}</span></div>
  <div class="row"><span class="label">Document Type / No.</span><span class="val">{escape(ewb.doc_type)} / {escape(ewb.source_document_number)}</span></div>
  <div class="row"><span class="label">Status</span><span class="val">{escape(ewb.status.upper())}</span></div>
  <div class="row"><span class="label">Vehicle No.</span><span class="val">{escape(ewb.vehicle_number or 'Part-A Only')}</span></div>
  <div class="row"><span class="label">Transporter</span><span class="val">{escape(ewb.transporter_name or 'SELF')} ({escape(ewb.transporter_id or '—')})</span></div>
  <div class="row"><span class="label">Distance</span><span class="val">{ewb.distance_km} km</span></div>
  <div class="row"><span class="label">Generated At</span><span class="val">{escape(str(ewb.generated_at or ''))}</span></div>
  <div class="row"><span class="label">Valid Until</span><span class="val">{escape(str(ewb.valid_until or ''))}</span></div>
  <div class="no-print" style="margin-top:20px;text-align:right;">
    <button onclick="window.print()" style="padding:8px 16px;background:#0f172a;color:#fff;border:0;border-radius:8px;cursor:pointer;">Print / Save PDF</button>
  </div>
</div></body></html>"""
    return HttpResponse(html, content_type='text/html; charset=utf-8')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def generate_einvoice_view(request):
    tenant = _get_tenant(request.user)
    invoice_id = request.data.get('invoice_id')
    if not invoice_id:
        return Response({'error': 'invoice_id is required.'}, status=400)
    try:
        einv, created = generate_einvoice_for_invoice(
            tenant, invoice_id, idempotency_key=request.headers.get('Idempotency-Key', '')
        )
        return Response(
            {**_serialize_einvoice(einv), 'idempotent_replay': not created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )
    except SalesInvoice.DoesNotExist:
        return Response({'error': 'Invoice not found.'}, status=404)
    except PeriOneQuotaExceededError as exc:
        return Response({'error': exc.message}, status=402)
    except PeriOneAPIError as exc:
        return Response({'error': exc.message}, status=exc.status_code or 502)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def cancel_einvoice_view(request, pk):
    tenant = _get_tenant(request.user)
    try:
        einv = cancel_einvoice(tenant, pk, request.data, expected_version=request.data.get('version'))
        return Response(_serialize_einvoice(einv))
    except EInvoice.DoesNotExist:
        return Response({'error': 'e-Invoice not found.'}, status=404)
    except OptimisticLockError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)
    except PeriOneAPIError as exc:
        return Response({'error': exc.message}, status=exc.status_code or 400)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def sample_walkthrough_view(request):
    tenant = _get_tenant(request.user)
    try:
        result = run_sample_walkthrough(tenant)
        return Response({
            'eway_bill': _serialize_ewb(result['ewb']),
            'simulated': result['simulated'],
            'sample_doc_no': result['sample_doc_no'],
            'message': 'Sandbox Demo e-Way Bill created for training (not valid for transit).',
        }, status=status.HTTP_201_CREATED)
    except PeriOneAPIError as exc:
        return Response({'error': exc.message}, status=exc.status_code or 502)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def clear_demo_records_view(request):
    tenant = _get_tenant(request.user)
    counts = clear_demo_records(tenant)
    return Response({'cleared': counts, 'message': 'All Sandbox Demo records removed.'})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def lookup_gstin_view(request):
    gstin = (request.query_params.get('gstin') or '').strip().upper()
    if len(gstin) != 15:
        return Response({'error': 'Valid 15-character GSTIN is required.'}, status=400)
    tenant = _get_tenant(request.user)
    try:
        return Response(PeriOneGateway(tenant).get_gstin_details(gstin))
    except PeriOneAPIError as exc:
        return Response({'error': exc.message}, status=exc.status_code or 502)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def lookup_hsn_view(request):
    hsn = (request.query_params.get('hsn') or '').strip()
    if not hsn.isdigit() or len(hsn) < 4:
        return Response({'error': 'Valid HSN code (at least 4 digits) is required.'}, status=400)
    tenant = _get_tenant(request.user)
    try:
        return Response(PeriOneGateway(tenant).get_hsn_details(hsn))
    except PeriOneAPIError as exc:
        return Response({'error': exc.message}, status=exc.status_code or 502)
