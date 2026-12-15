"""
Two-Phase Odoo/Zoho-style e-Way Bill, e-Way Challan, and e-Invoice service.

Critical backend design:
- NEVER holds a Postgres transaction or row lock open during an external HTTP call.
- Uses Two-Phase Claim (TX1 <= 5ms) -> Execute HTTP (outside DB TX) -> Finalize (TX2 <= 5ms).
- Enforces strict pre-flight validation with zero hardcoded pincode/HSN fallbacks.
- Supports combined 1-click IRN + e-Way Bill generation for B2B invoices >= threshold.
"""
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from billing.models import SalesInvoice
from billing.models_sidecar import DeliveryChallan, EInvoice, EWayBill
from inventory.models import StockTransfer

from .client import PeriOneAPIError
from .gateway import PeriOneGateway
from .validators import PreFlightValidationError, validate_einvoice_payload, validate_eway_payload


class OptimisticLockError(Exception):
    """Raised when a stale version is supplied on a concurrent update."""


class ConflictError(Exception):
    """Raised when a document already has an in-flight submission."""


def _get_tenant(user):
    return getattr(user, 'active_tenant', user)


def _parse_perione_dt(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    for fmt in ('%d/%m/%Y %I:%M:%S %p', '%Y-%m-%d %H:%M:%S', '%d/%m/%Y %H:%M:%S', '%d/%m/%Y'):
        try:
            dt = datetime.strptime(str(raw).strip(), fmt)
            return timezone.make_aware(dt) if timezone.is_naive(dt) else dt
        except ValueError:
            continue
    return None


def _state_code(val: Any) -> int:
    text = str(val or '').strip()
    if len(text) >= 2 and text[:2].isdigit():
        return int(text[:2])
    return 0


def _digits_only(val: Any) -> str:
    return ''.join(ch for ch in str(val or '') if ch.isdigit())


def _resolve_doc_kwargs(
    *,
    invoice_id: Optional[str] = None,
    challan_id: Optional[str] = None,
    transfer_id: Optional[str] = None,
) -> tuple[str, str, dict[str, Any]]:
    if sum(bool(x) for x in (invoice_id, challan_id, transfer_id)) != 1:
        raise ValueError('Provide exactly one of invoice_id, challan_id, or transfer_id.')
    if invoice_id:
        return 'INV', str(invoice_id), {'invoice_id': invoice_id}
    if challan_id:
        return 'CHL', str(challan_id), {'delivery_challan_id': challan_id}
    return 'TRF', str(transfer_id), {'stock_transfer_id': transfer_id}


def _load_document(tenant, doc_kind: str, doc_id: str):
    if doc_kind == 'INV':
        return (
            SalesInvoice.objects.select_related('customer')
            .prefetch_related('items__product')
            .get(pk=doc_id, created_by=tenant)
        )
    if doc_kind == 'CHL':
        return (
            DeliveryChallan.objects.select_related('customer')
            .prefetch_related('items__product')
            .get(pk=doc_id, created_by=tenant)
        )
    return (
        StockTransfer.objects.select_related('source_warehouse', 'destination_warehouse', 'product')
        .get(pk=doc_id, created_by=tenant)
    )


def _build_invoice_ewb_payload(invoice: SalesInvoice, tenant, transport: dict[str, Any], from_gstin: str) -> dict[str, Any]:
    customer = invoice.customer
    from_pin = str(transport.get('from_pincode') or getattr(tenant, 'pincode', '') or '').strip()
    to_pin = str(transport.get('to_pincode') or getattr(customer, 'pincode', '') or '').strip()
    from_state = _state_code(from_gstin[:2] if from_gstin else getattr(tenant, 'state', ''))
    to_gstin = (customer.gstin if customer and customer.gstin else 'URP').strip().upper() or 'URP'
    to_state = _state_code(to_gstin[:2] if to_gstin != 'URP' else invoice.place_of_supply) or from_state
    is_inter = from_state != to_state

    item_list = []
    total_taxable = Decimal('0.00')
    total_tax = Decimal('0.00')
    for it in invoice.items.all():
        tax = Decimal(str(getattr(it, 'tax', 0) or 0))
        amount = Decimal(str(getattr(it, 'amount', 0) or 0))
        taxable = max(Decimal('0.00'), amount - tax)
        total_taxable += taxable
        total_tax += tax
        rate = float(getattr(getattr(it, 'product', None), 'tax', 0) or 0)
        hsn = _digits_only(getattr(it, 'hsn_sac_code', '') or getattr(getattr(it, 'product', None), 'hsn_sac_code', ''))
        item_list.append({
            'productName': (getattr(getattr(it, 'product', None), 'name', '') or 'Item')[:100],
            'productDesc': (getattr(getattr(it, 'product', None), 'name', '') or 'Item')[:100],
            'hsnCode': hsn,
            'quantity': float(getattr(it, 'quantity', 1) or 1),
            'qtyUnit': str(getattr(it, 'unit', '') or 'NOS')[:10].upper(),
            'cgstRate': 0 if is_inter else round(rate / 2, 2),
            'sgstRate': 0 if is_inter else round(rate / 2, 2),
            'igstRate': rate if is_inter else 0,
            'cessRate': 0,
            'cessNonadvol': 0,
            'taxableAmount': float(taxable),
        })

    return {
        'supplyType': 'O',
        'subSupplyType': str(transport.get('sub_supply_type') or '1'),
        'subSupplyDesc': str(transport.get('sub_supply_desc') or ''),
        'docType': 'INV',
        'docNo': invoice.invoice_number,
        'docDate': invoice.invoice_date.strftime('%d/%m/%Y'),
        'fromGstin': from_gstin,
        'fromTrdName': (getattr(tenant, 'business_name', '') or getattr(tenant, 'username', ''))[:100],
        'fromAddr1': (getattr(tenant, 'business_address', '') or '')[:100],
        'fromAddr2': '',
        'fromPlace': (getattr(tenant, 'city', '') or getattr(tenant, 'state', '') or '')[:50],
        'fromPincode': from_pin,
        'actFromStateCode': from_state,
        'fromStateCode': from_state,
        'toGstin': to_gstin,
        'toTrdName': (invoice.customer_name or (customer.name if customer else ''))[:100],
        'toAddr1': (customer.address if customer and customer.address else '')[:100],
        'toAddr2': '',
        'toPlace': (invoice.place_of_supply or '')[:50],
        'toPincode': to_pin,
        'actToStateCode': to_state,
        'toStateCode': to_state,
        'transactionType': 1,
        'otherValue': 0,
        'totalValue': float(total_taxable),
        'cgstValue': 0 if is_inter else round(float(total_tax) / 2, 2),
        'sgstValue': 0 if is_inter else round(float(total_tax) / 2, 2),
        'igstValue': round(float(total_tax), 2) if is_inter else 0,
        'cessValue': 0,
        'cessNonAdvolValue': 0,
        'totInvValue': float(invoice.total_amount),
        'transporterId': str(transport.get('transporter_id') or '').strip().upper(),
        'transporterName': str(transport.get('transporter_name') or '').strip(),
        'transDocNo': str(transport.get('trans_doc_no') or '').strip(),
        'transMode': str(transport.get('trans_mode') or '1'),
        'transDistance': int(transport.get('distance_km') or 0),
        'transDocDate': str(transport.get('trans_doc_date') or invoice.invoice_date.strftime('%d/%m/%Y')),
        'vehicleNo': str(transport.get('vehicle_no') or transport.get('vehicle_number') or '').strip().upper().replace(' ', ''),
        'vehicleType': str(transport.get('vehicle_type') or 'R'),
        'itemList': item_list,
    }


def _build_challan_ewb_payload(challan: DeliveryChallan, tenant, transport: dict[str, Any], from_gstin: str) -> dict[str, Any]:
    customer = getattr(challan, 'customer', None)
    from_pin = str(transport.get('from_pincode') or getattr(tenant, 'pincode', '') or '').strip()
    to_pin = str(transport.get('to_pincode') or getattr(customer, 'pincode', '') or '').strip()
    from_state = _state_code(from_gstin[:2] if from_gstin else getattr(tenant, 'state', ''))
    to_gstin = (customer.gstin if customer and customer.gstin else 'URP').strip().upper() or 'URP'
    to_state = _state_code(to_gstin[:2] if to_gstin != 'URP' else getattr(challan, 'place_of_supply', '')) or from_state
    total_val = float(getattr(challan, 'total_amount', 0) or 0)
    doc_date = getattr(challan, 'date', None) or timezone.now().date()

    item_list = []
    for it in challan.items.all():
        hsn = _digits_only(getattr(it, 'hsn_sac_code', '') or getattr(getattr(it, 'product', None), 'hsn_sac_code', ''))
        item_list.append({
            'productName': (getattr(getattr(it, 'product', None), 'name', '') or 'Goods')[:100],
            'productDesc': (getattr(getattr(it, 'product', None), 'name', '') or 'Goods')[:100],
            'hsnCode': hsn,
            'quantity': float(getattr(it, 'quantity', 1) or 1),
            'qtyUnit': str(getattr(it, 'unit', '') or 'NOS')[:10].upper(),
            'cgstRate': 0,
            'sgstRate': 0,
            'igstRate': 0,
            'cessRate': 0,
            'cessNonadvol': 0,
            'taxableAmount': float(getattr(it, 'amount', 0) or 0),
        })

    return {
        'supplyType': 'O',
        'subSupplyType': str(transport.get('sub_supply_type') or '4'),
        'subSupplyDesc': str(transport.get('sub_supply_desc') or 'Delivery Challan Movement'),
        'docType': 'CHL',
        'docNo': challan.challan_number,
        'docDate': doc_date.strftime('%d/%m/%Y'),
        'fromGstin': from_gstin,
        'fromTrdName': (getattr(tenant, 'business_name', '') or getattr(tenant, 'username', ''))[:100],
        'fromAddr1': (getattr(tenant, 'business_address', '') or '')[:100],
        'fromAddr2': '',
        'fromPlace': (getattr(tenant, 'city', '') or getattr(tenant, 'state', '') or '')[:50],
        'fromPincode': from_pin,
        'actFromStateCode': from_state,
        'fromStateCode': from_state,
        'toGstin': to_gstin,
        'toTrdName': (getattr(challan, 'customer_name', '') or (customer.name if customer else ''))[:100],
        'toAddr1': (getattr(customer, 'address', '') or '')[:100],
        'toAddr2': '',
        'toPlace': (getattr(challan, 'place_of_supply', '') or '')[:50],
        'toPincode': to_pin,
        'actToStateCode': to_state,
        'toStateCode': to_state,
        'transactionType': 1,
        'otherValue': 0,
        'totalValue': total_val,
        'cgstValue': 0,
        'sgstValue': 0,
        'igstValue': 0,
        'cessValue': 0,
        'cessNonAdvolValue': 0,
        'totInvValue': total_val,
        'transporterId': str(transport.get('transporter_id') or '').strip().upper(),
        'transporterName': str(transport.get('transporter_name') or '').strip(),
        'transDocNo': str(transport.get('trans_doc_no') or '').strip(),
        'transMode': str(transport.get('trans_mode') or '1'),
        'transDistance': int(transport.get('distance_km') or 0),
        'transDocDate': str(transport.get('trans_doc_date') or doc_date.strftime('%d/%m/%Y')),
        'vehicleNo': str(transport.get('vehicle_no') or transport.get('vehicle_number') or getattr(challan, 'vehicle_number', '') or '').strip().upper().replace(' ', ''),
        'vehicleType': str(transport.get('vehicle_type') or 'R'),
        'itemList': item_list,
    }


def _build_transfer_ewb_payload(transfer: StockTransfer, tenant, transport: dict[str, Any], from_gstin: str) -> dict[str, Any]:
    src = getattr(transfer, 'source_warehouse', None)
    dst = getattr(transfer, 'destination_warehouse', None)
    from_pin = str(transport.get('from_pincode') or getattr(src, 'pincode', '') or getattr(tenant, 'pincode', '') or '').strip()
    to_pin = str(transport.get('to_pincode') or getattr(dst, 'pincode', '') or '').strip()
    from_state = _state_code(from_gstin[:2] if from_gstin else getattr(src, 'state', ''))
    to_state = _state_code(getattr(dst, 'state', '')) or from_state
    doc_date = getattr(transfer, 'transfer_date', None) or timezone.now().date()
    if hasattr(doc_date, 'date'):
        doc_date = doc_date.date()
    total_val = float(getattr(transfer, 'total_value', 0) or 0)
    prod = getattr(transfer, 'product', None)
    hsn = _digits_only(getattr(prod, 'hsn_sac_code', ''))

    return {
        'supplyType': 'O',
        'subSupplyType': '5',
        'subSupplyDesc': 'Warehouse Stock Transfer',
        'docType': 'CHL',
        'docNo': str(getattr(transfer, 'transfer_number', '') or transfer.id)[:16],
        'docDate': doc_date.strftime('%d/%m/%Y'),
        'fromGstin': from_gstin,
        'fromTrdName': (getattr(src, 'name', '') or '')[:100],
        'fromAddr1': (getattr(src, 'address', '') or '')[:100],
        'fromAddr2': '',
        'fromPlace': (getattr(src, 'state', '') or '')[:50],
        'fromPincode': from_pin,
        'actFromStateCode': from_state,
        'fromStateCode': from_state,
        'toGstin': from_gstin,
        'toTrdName': (getattr(dst, 'name', '') or '')[:100],
        'toAddr1': (getattr(dst, 'address', '') or '')[:100],
        'toAddr2': '',
        'toPlace': (getattr(dst, 'state', '') or '')[:50],
        'toPincode': to_pin,
        'actToStateCode': to_state,
        'toStateCode': to_state,
        'transactionType': 1,
        'otherValue': 0,
        'totalValue': total_val,
        'cgstValue': 0,
        'sgstValue': 0,
        'igstValue': 0,
        'cessValue': 0,
        'cessNonAdvolValue': 0,
        'totInvValue': total_val,
        'transporterId': str(transport.get('transporter_id') or '').strip().upper(),
        'transporterName': str(transport.get('transporter_name') or '').strip(),
        'transDocNo': str(transport.get('trans_doc_no') or '').strip(),
        'transMode': str(transport.get('trans_mode') or '1'),
        'transDistance': int(transport.get('distance_km') or 0),
        'transDocDate': str(transport.get('trans_doc_date') or doc_date.strftime('%d/%m/%Y')),
        'vehicleNo': str(transport.get('vehicle_no') or transport.get('vehicle_number') or '').strip().upper().replace(' ', ''),
        'vehicleType': str(transport.get('vehicle_type') or 'R'),
        'itemList': [{
            'productName': (getattr(prod, 'name', '') or 'Transferred Stock')[:100],
            'productDesc': (getattr(prod, 'name', '') or 'Transferred Stock')[:100],
            'hsnCode': hsn,
            'quantity': float(getattr(transfer, 'quantity', 1) or 1),
            'qtyUnit': str(getattr(prod, 'unit', '') or 'NOS')[:10].upper(),
            'cgstRate': 0,
            'sgstRate': 0,
            'igstRate': 0,
            'cessRate': 0,
            'cessNonadvol': 0,
            'taxableAmount': total_val,
        }],
    }


def _build_einvoice_payload(
    invoice: SalesInvoice,
    tenant,
    creds_gstin: str,
    from_pincode: str = '',
    to_pincode: str = '',
) -> dict[str, Any]:
    customer = invoice.customer
    from_pin = _digits_only(from_pincode or getattr(tenant, 'pincode', ''))
    to_pin = _digits_only(to_pincode or getattr(customer, 'pincode', ''))
    from_state = _state_code(creds_gstin[:2])
    to_gstin = (customer.gstin if customer and customer.gstin else '').strip().upper()
    to_state = _state_code(to_gstin[:2] if to_gstin else invoice.place_of_supply) or from_state

    return {
        'Version': '1.1',
        'TranDtls': {'TaxSch': 'GST', 'SupTyp': 'B2B', 'RegRev': 'N'},
        'DocDtls': {
            'Typ': 'INV',
            'No': invoice.invoice_number,
            'Dt': invoice.invoice_date.strftime('%d/%m/%Y'),
        },
        'SellerDtls': {
            'Gstin': creds_gstin,
            'LglNm': getattr(tenant, 'business_name', '') or tenant.username,
            'Addr1': (getattr(tenant, 'business_address', '') or '')[:100],
            'Loc': getattr(tenant, 'city', '') or getattr(tenant, 'state', '') or '',
            'Pin': int(from_pin) if from_pin else 0,
            'Stcd': f'{from_state:02d}' if from_state else '',
        },
        'BuyerDtls': {
            'Gstin': to_gstin,
            'LglNm': invoice.customer_name or (customer.name if customer else ''),
            'Pos': f'{to_state:02d}' if to_state else '',
            'Addr1': (customer.address if customer and customer.address else '')[:100],
            'Loc': invoice.place_of_supply or '',
            'Pin': int(to_pin) if to_pin else 0,
            'Stcd': f'{to_state:02d}' if to_state else '',
        },
        'ValDtls': {'TotInvVal': float(invoice.total_amount)},
        'ItemList': [
            {
                'SlNo': str(idx),
                'PrdDesc': (it.product.name if it.product else 'Item')[:100],
                'HsnCd': _digits_only(it.hsn_sac_code or (it.product.hsn_sac_code if it.product else '')),
                'Qty': float(it.quantity),
                'Unit': (it.unit or 'NOS')[:8],
                'UnitPrice': float(it.price),
                'TotAmt': float(it.amount),
                'Discount': float(it.discount),
                'AssAmt': float(it.amount - it.tax),
                'GstRt': float(getattr(it.product, 'tax', 0) or 0),
            }
            for idx, it in enumerate(invoice.items.all(), 1)
        ],
    }


def save_eway_bill_draft(
    tenant,
    *,
    invoice_id: Optional[str] = None,
    challan_id: Optional[str] = None,
    transfer_id: Optional[str] = None,
    data: Optional[dict[str, Any]] = None,
    expected_version: Optional[int] = None,
) -> EWayBill:
    """Persist Draft Transport Details on a document before calling PeriOne/NIC."""
    data = data or {}
    doc_kind, doc_id, fk_kwargs = _resolve_doc_kwargs(
        invoice_id=invoice_id, challan_id=challan_id, transfer_id=transfer_id
    )
    gw = PeriOneGateway(tenant)
    cfg = gw.get_or_create_config()

    with transaction.atomic():
        # Verify tenant owns the source document (IDOR guard)
        _load_document(tenant, doc_kind, doc_id)
        existing = (
            EWayBill.objects.select_for_update()
            .filter(created_by=tenant, status__in=['draft', 'generated', 'submitting'], **fk_kwargs)
            .first()
        )
        if existing:
            if existing.status != 'draft':
                raise ConflictError(f'Cannot edit draft transport details when status is "{existing.status}".')
            if expected_version is not None and existing.version != int(expected_version):
                raise OptimisticLockError('Draft E-Way Bill was modified by another user. Refresh and retry.')
            updated = EWayBill.objects.filter(pk=existing.pk, version=existing.version).update(
                vehicle_number=str(data.get('vehicle_no', existing.vehicle_number) or '').strip().upper(),
                vehicle_type=str(data.get('vehicle_type', existing.vehicle_type) or 'R'),
                trans_mode=str(data.get('trans_mode', existing.trans_mode) or '1'),
                transporter_name=str(data.get('transporter_name', existing.transporter_name) or '').strip(),
                transporter_id=str(data.get('transporter_id', existing.transporter_id) or '').strip().upper(),
                trans_doc_no=str(data.get('trans_doc_no', existing.trans_doc_no) or '').strip(),
                trans_doc_date=str(data.get('trans_doc_date', existing.trans_doc_date) or '').strip(),
                distance_km=int(data.get('distance_km', existing.distance_km) or 0),
                sub_supply_type=str(data.get('sub_supply_type', existing.sub_supply_type) or '1'),
                from_pincode=str(data.get('from_pincode', existing.from_pincode) or '').strip(),
                to_pincode=str(data.get('to_pincode', existing.to_pincode) or '').strip(),
                version=F('version') + 1,
                updated_at=timezone.now(),
            )
            if not updated:
                raise OptimisticLockError('Concurrent modification detected on draft E-Way Bill.')
            existing.refresh_from_db()
            return existing

        try:
            return EWayBill.objects.create(
                doc_type='INV' if doc_kind == 'INV' else 'CHL',
                supply_type='O',
                sub_supply_type=str(data.get('sub_supply_type') or ('4' if doc_kind == 'CHL' else '5' if doc_kind == 'TRF' else '1')),
                vehicle_number=str(data.get('vehicle_no') or '').strip().upper(),
                vehicle_type=str(data.get('vehicle_type') or 'R'),
                trans_mode=str(data.get('trans_mode') or '1'),
                transporter_name=str(data.get('transporter_name') or '').strip(),
                transporter_id=str(data.get('transporter_id') or '').strip().upper(),
                trans_doc_no=str(data.get('trans_doc_no') or '').strip(),
                trans_doc_date=str(data.get('trans_doc_date') or '').strip(),
                distance_km=int(data.get('distance_km') or 0),
                from_pincode=str(data.get('from_pincode') or '').strip(),
                to_pincode=str(data.get('to_pincode') or '').strip(),
                is_demo=(cfg.mode != 'live'),
                status='draft',
                version=1,
                created_by=tenant,
                **fk_kwargs,
            )
        except IntegrityError as exc:
            raise ConflictError('An active E-Way Bill draft already exists for this document.') from exc


def generate_eway_bill_for_document(
    tenant,
    *,
    invoice_id: Optional[str] = None,
    challan_id: Optional[str] = None,
    transfer_id: Optional[str] = None,
    transport: Optional[dict[str, Any]] = None,
    idempotency_key: str = '',
    request_id: str = '',
) -> tuple[EWayBill, bool]:
    """Two-Phase Claim -> Execute HTTP (outside DB TX) -> Finalize."""
    transport = transport or {}
    doc_kind, doc_id, fk_kwargs = _resolve_doc_kwargs(
        invoice_id=invoice_id, challan_id=challan_id, transfer_id=transfer_id
    )
    gw = PeriOneGateway(tenant, request_id=request_id)
    cfg = gw.get_or_create_config()
    creds = gw.resolve_credentials('eway', cfg)
    is_demo = cfg.mode != 'live'
    idem = idempotency_key or f'{tenant.id}:{doc_kind}:{doc_id}:gen_ewb'

    # ── Phase 0: Load document & build/validate payload (read-only) ──
    doc = _load_document(tenant, doc_kind, doc_id)
    if doc_kind == 'INV':
        payload = _build_invoice_ewb_payload(doc, tenant, transport, creds.gstin)
        ref_model = 'SalesInvoice'
    elif doc_kind == 'CHL':
        payload = _build_challan_ewb_payload(doc, tenant, transport, creds.gstin)
        ref_model = 'DeliveryChallan'
    else:
        payload = _build_transfer_ewb_payload(doc, tenant, transport, creds.gstin)
        ref_model = 'StockTransfer'

    validate_eway_payload(payload)

    # ── Phase 1 (TX1 <= 5ms): Claim row atomically as 'submitting' ──
    with transaction.atomic():
        active = (
            EWayBill.objects.select_for_update()
            .filter(created_by=tenant, status__in=['draft', 'submitting', 'generated'], **fk_kwargs)
            .first()
        )
        if active and active.status == 'generated':
            return active, False
        if active and active.status == 'submitting':
            raise ConflictError('An E-Way Bill submission is already in progress for this document.')

        if active and active.status == 'draft':
            EWayBill.objects.filter(pk=active.pk).update(
                status='submitting',
                idempotency_key=idem,
                vehicle_number=payload['vehicleNo'],
                vehicle_type=payload['vehicleType'],
                trans_mode=payload['transMode'],
                transporter_name=payload['transporterName'],
                transporter_id=payload['transporterId'],
                trans_doc_no=payload['transDocNo'],
                trans_doc_date=payload['transDocDate'],
                distance_km=int(payload['transDistance'] or 0),
                from_pincode=str(payload['fromPincode']),
                to_pincode=str(payload['toPincode']),
                is_demo=is_demo,
                version=F('version') + 1,
                updated_at=timezone.now(),
            )
            ewb_id = active.pk
        else:
            try:
                created_row = EWayBill.objects.create(
                    doc_type=payload['docType'],
                    supply_type=payload['supplyType'],
                    sub_supply_type=payload['subSupplyType'],
                    vehicle_number=payload['vehicleNo'],
                    vehicle_type=payload['vehicleType'],
                    trans_mode=payload['transMode'],
                    transporter_name=payload['transporterName'],
                    transporter_id=payload['transporterId'],
                    trans_doc_no=payload['transDocNo'],
                    trans_doc_date=payload['transDocDate'],
                    distance_km=int(payload['transDistance'] or 0),
                    from_pincode=str(payload['fromPincode']),
                    to_pincode=str(payload['toPincode']),
                    is_demo=is_demo,
                    idempotency_key=idem,
                    status='submitting',
                    version=1,
                    created_by=tenant,
                    **fk_kwargs,
                )
                ewb_id = created_row.pk
            except IntegrityError as exc:
                raise ConflictError('Another request already started generating an E-Way Bill for this document.') from exc

    # ── Phase 2: External HTTP call (STRICTLY OUTSIDE any DB transaction!) ──
    try:
        res = gw.generate_eway_bill(
            payload,
            idempotency_key=idem,
            reference_model=ref_model,
            reference_id=doc_id,
            consume_credit=True,
            config=cfg,
        )
    except PeriOneAPIError as exc:
        # Leave in 'submitting' on timeout so reconciliation checks before retry; mark 'failed' on definite error
        with transaction.atomic():
            EWayBill.objects.filter(pk=ewb_id).update(
                status='submitting' if exc.is_timeout else 'failed',
                last_error=str(exc.message)[:1000],
                version=F('version') + 1,
                updated_at=timezone.now(),
            )
        raise

    # ── Phase 3 (TX2 <= 5ms): Finalize 'generated' ──
    ewb_no = str(res.get('ewayBillNo') or (res.get('data') or {}).get('ewayBillNo') or '')
    gen_dt = _parse_perione_dt(res.get('ewayBillDate')) or timezone.now()
    valid_dt = _parse_perione_dt(res.get('validUpto')) or (gen_dt + timedelta(days=1))

    with transaction.atomic():
        EWayBill.objects.filter(pk=ewb_id).update(
            eway_bill_number=ewb_no,
            generated_at=gen_dt,
            valid_until=valid_dt,
            status='generated',
            last_error='',
            raw_response=res,
            version=F('version') + 1,
            updated_at=timezone.now(),
        )
        ewb = EWayBill.objects.select_related('invoice', 'delivery_challan', 'stock_transfer').get(pk=ewb_id)
    return ewb, True


def update_eway_bill_part_b(tenant, ewb_id: str, data: dict[str, Any], expected_version: Optional[int] = None, request_id: str = '') -> EWayBill:
    # TX1: Read + optimistic lock check (no external call inside TX)
    with transaction.atomic():
        ewb = EWayBill.objects.select_for_update().get(pk=ewb_id, created_by=tenant)
        if expected_version is not None and ewb.version != int(expected_version):
            raise OptimisticLockError('E-Way Bill was modified by another request. Refresh and retry.')
        if ewb.status != 'generated':
            raise PeriOneAPIError(f'Cannot update Part-B when status is "{ewb.status}".', status_code=400)
        snapshot_version = ewb.version
        payload = {
            'ewbNo': ewb.eway_bill_number,
            'vehicleNo': str(data.get('vehicle_no') or ewb.vehicle_number).strip().upper().replace(' ', ''),
            'fromPlace': str(data.get('from_place') or getattr(tenant, 'city', '') or '').strip(),
            'fromState': int(data.get('from_state') or _state_code(getattr(tenant, 'gstin', '')[:2]) or 29),
            'reasonCode': str(data.get('reason_code') or '1'),
            'reasonRem': str(data.get('reason_rem') or 'Vehicle updated'),
            'transDocNo': str(data.get('trans_doc_no', ewb.trans_doc_no) or '').strip(),
            'transDocDate': str(data.get('trans_doc_date', ewb.trans_doc_date) or '').strip(),
            'transMode': str(data.get('trans_mode') or ewb.trans_mode or '1'),
        }

    # Phase 2: External HTTP call outside DB TX
    gw = PeriOneGateway(tenant, request_id=request_id)
    res = gw.update_part_b(payload, reference_model='EWayBill', reference_id=ewb_id)
    valid_dt = _parse_perione_dt(res.get('validUpto')) or ewb.valid_until

    # TX2: Finalize with optimistic lock guard
    with transaction.atomic():
        updated = EWayBill.objects.filter(pk=ewb_id, created_by=tenant, version=snapshot_version).update(
            vehicle_number=payload['vehicleNo'],
            trans_mode=payload['transMode'],
            trans_doc_no=payload['transDocNo'],
            trans_doc_date=payload['transDocDate'],
            valid_until=valid_dt,
            raw_response={**(ewb.raw_response or {}), 'last_part_b_update': res},
            version=F('version') + 1,
            updated_at=timezone.now(),
        )
        if not updated:
            raise OptimisticLockError('Concurrent modification detected while updating Part-B.')
        return EWayBill.objects.select_related('invoice', 'delivery_challan', 'stock_transfer').get(pk=ewb_id)


def extend_eway_bill_validity(tenant, ewb_id: str, data: dict[str, Any], expected_version: Optional[int] = None, request_id: str = '') -> EWayBill:
    with transaction.atomic():
        ewb = EWayBill.objects.select_for_update().get(pk=ewb_id, created_by=tenant)
        if expected_version is not None and ewb.version != int(expected_version):
            raise OptimisticLockError('E-Way Bill was modified by another request. Refresh and retry.')
        if ewb.status != 'generated':
            raise PeriOneAPIError(f'Cannot extend validity when status is "{ewb.status}".', status_code=400)
        snapshot_version = ewb.version
        payload = {
            'ewbNo': ewb.eway_bill_number,
            'vehicleNo': str(data.get('vehicle_no') or ewb.vehicle_number).strip().upper().replace(' ', ''),
            'fromPlace': str(data.get('from_place') or getattr(tenant, 'city', '') or '').strip(),
            'fromStateCode': int(data.get('from_state') or _state_code(getattr(tenant, 'gstin', '')[:2]) or 29),
            'remainingDistance': int(data.get('remaining_distance') or 0),
            'transDocNo': str(data.get('trans_doc_no', ewb.trans_doc_no) or '').strip(),
            'transDocDate': str(data.get('trans_doc_date', ewb.trans_doc_date) or '').strip(),
            'transMode': str(data.get('trans_mode') or ewb.trans_mode or '1'),
            'extnRsnCode': int(data.get('reason_code') or 1),
            'extnRemarks': str(data.get('remarks') or 'Transit delay'),
            'fromPincode': int(_digits_only(data.get('from_pincode') or ewb.from_pincode) or 0),
            'consignmentStatus': 'M',
            'transitType': '',
        }

    gw = PeriOneGateway(tenant, request_id=request_id)
    res = gw.extend_eway_validity(payload, reference_model='EWayBill', reference_id=ewb_id)
    valid_dt = _parse_perione_dt(res.get('validUpto')) or ewb.valid_until

    with transaction.atomic():
        updated = EWayBill.objects.filter(pk=ewb_id, created_by=tenant, version=snapshot_version).update(
            valid_until=valid_dt,
            raw_response={**(ewb.raw_response or {}), 'last_extend': res},
            version=F('version') + 1,
            updated_at=timezone.now(),
        )
        if not updated:
            raise OptimisticLockError('Concurrent modification detected while extending validity.')
        return EWayBill.objects.select_related('invoice', 'delivery_challan', 'stock_transfer').get(pk=ewb_id)


def cancel_eway_bill(tenant, ewb_id: str, data: dict[str, Any], expected_version: Optional[int] = None, request_id: str = '') -> EWayBill:
    with transaction.atomic():
        ewb = EWayBill.objects.select_for_update().get(pk=ewb_id, created_by=tenant)
        if expected_version is not None and ewb.version != int(expected_version):
            raise OptimisticLockError('E-Way Bill was modified by another request. Refresh and retry.')
        if ewb.status == 'cancelled':
            return ewb
        if ewb.status == 'draft':
            EWayBill.objects.filter(pk=ewb.pk, version=ewb.version).update(
                status='cancelled', cancelled_at=timezone.now(), cancel_reason='Draft discarded', version=F('version') + 1
            )
            ewb.refresh_from_db()
            return ewb
        snapshot_version = ewb.version
        payload = {
            'ewbNo': ewb.eway_bill_number,
            'cancelRsnCode': int(data.get('reason_code') or 2),
            'cancelRmrk': str(data.get('remarks') or 'Cancelled by user'),
        }

    gw = PeriOneGateway(tenant, request_id=request_id)
    res = gw.cancel_eway_bill(payload, reference_model='EWayBill', reference_id=ewb_id)

    with transaction.atomic():
        updated = EWayBill.objects.filter(pk=ewb_id, created_by=tenant, version=snapshot_version).update(
            status='cancelled',
            cancelled_at=timezone.now(),
            cancel_reason=payload['cancelRmrk'][:255],
            raw_response={**(ewb.raw_response or {}), 'cancel': res},
            version=F('version') + 1,
            updated_at=timezone.now(),
        )
        if not updated:
            raise OptimisticLockError('Concurrent modification detected while cancelling E-Way Bill.')
        return EWayBill.objects.select_related('invoice', 'delivery_challan', 'stock_transfer').get(pk=ewb_id)


def generate_einvoice_for_invoice(
    tenant,
    invoice_id: str,
    idempotency_key: str = '',
    request_id: str = '',
    from_pincode: str = '',
    to_pincode: str = '',
) -> tuple[EInvoice, bool]:
    idem = idempotency_key or f'{tenant.id}:EINV:{invoice_id}:generate'
    gw = PeriOneGateway(tenant, request_id=request_id)
    cfg = gw.get_or_create_config()
    creds = gw.resolve_credentials('einvoice', cfg)
    is_demo = cfg.mode != 'live'

    invoice = _load_document(tenant, 'INV', str(invoice_id))
    payload = _build_einvoice_payload(invoice, tenant, creds.gstin, from_pincode=from_pincode, to_pincode=to_pincode)
    validate_einvoice_payload(payload)

    # TX1: Claim
    with transaction.atomic():
        active = EInvoice.objects.select_for_update().filter(
            created_by=tenant, invoice_id=invoice_id, status__in=['pending', 'submitting', 'generated']
        ).first()
        if active and active.status == 'generated':
            return active, False
        if active and active.status == 'submitting':
            raise ConflictError('An e-Invoice submission is already in progress for this invoice.')
        if active:
            EInvoice.objects.filter(pk=active.pk).update(status='submitting', idempotency_key=idem, version=F('version') + 1)
            einv_id = active.pk
        else:
            try:
                created_row = EInvoice.objects.create(
                    invoice=invoice, is_demo=is_demo, idempotency_key=idem, status='submitting', version=1, created_by=tenant
                )
                einv_id = created_row.pk
            except IntegrityError as exc:
                raise ConflictError('Another request already started generating an e-Invoice for this invoice.') from exc

    # Phase 2: External HTTP outside DB TX
    try:
        res = gw.generate_einvoice(
            payload, idempotency_key=idem, reference_model='SalesInvoice', reference_id=invoice.id, consume_credit=True, config=cfg
        )
    except PeriOneAPIError as exc:
        with transaction.atomic():
            EInvoice.objects.filter(pk=einv_id).update(
                status='submitting' if exc.is_timeout else 'failed',
                last_error=str(exc.message)[:1000],
                version=F('version') + 1,
                updated_at=timezone.now(),
            )
        raise

    data = res.get('data') or res.get('Data') or res
    with transaction.atomic():
        EInvoice.objects.filter(pk=einv_id).update(
            irn=str(data.get('Irn') or data.get('irn') or ''),
            ack_number=str(data.get('AckNo') or data.get('ack_no') or ''),
            ack_date=_parse_perione_dt(data.get('AckDt')) or timezone.now(),
            signed_invoice=data.get('SignedInvoice') or payload,
            qr_code_data=str(data.get('SignedQRCode') or ''),
            status='generated',
            last_error='',
            version=F('version') + 1,
            updated_at=timezone.now(),
        )
        return EInvoice.objects.get(pk=einv_id), True


def generate_edi_for_invoice(
    tenant,
    invoice_id: str,
    transport: Optional[dict[str, Any]] = None,
    idempotency_key: str = '',
    request_id: str = '',
) -> dict[str, Any]:
    """Odoo-style 1-click EDI: generates IRN (+ EWB if B2B >= threshold & transport filled) or direct EWB."""
    transport = transport or {}
    gw = PeriOneGateway(tenant, request_id=request_id)
    cfg = gw.get_or_create_config()
    invoice = _load_document(tenant, 'INV', str(invoice_id))
    is_b2b = bool(invoice.customer and invoice.customer.gstin and len(invoice.customer.gstin.strip()) == 15)
    above_threshold = Decimal(str(invoice.total_amount or 0)) >= Decimal(str(cfg.ewb_threshold or 50000))

    einvoice_obj = None
    ewb_obj = None
    if is_b2b and cfg.einvoice_enabled:
        einvoice_obj, _ = generate_einvoice_for_invoice(
            tenant,
            invoice_id,
            idempotency_key=f'{idempotency_key}:einv' if idempotency_key else '',
            request_id=request_id,
            from_pincode=str(transport.get('from_pincode') or ''),
            to_pincode=str(transport.get('to_pincode') or ''),
        )

    if cfg.ewaybill_enabled and (above_threshold or transport.get('force_ewb')):
        ewb_obj, _ = generate_eway_bill_for_document(
            tenant,
            invoice_id=invoice_id,
            transport=transport,
            idempotency_key=f'{idempotency_key}:ewb' if idempotency_key else '',
            request_id=request_id,
        )

    return {'einvoice': einvoice_obj, 'eway_bill': ewb_obj}


def cancel_einvoice(tenant, einv_id: str, data: dict[str, Any], expected_version: Optional[int] = None, request_id: str = '') -> EInvoice:
    with transaction.atomic():
        einv = EInvoice.objects.select_for_update().get(pk=einv_id, created_by=tenant)
        if expected_version is not None and einv.version != int(expected_version):
            raise OptimisticLockError('e-Invoice was modified by another request. Refresh and retry.')
        if einv.status == 'cancelled':
            return einv
        snapshot_version = einv.version
        payload = {
            'Irn': einv.irn,
            'CnlRsn': str(data.get('reason_code') or '1'),
            'CnlRem': str(data.get('remarks') or 'Cancelled by user'),
        }

    gw = PeriOneGateway(tenant, request_id=request_id)
    gw.cancel_einvoice(payload, reference_model='EInvoice', reference_id=einv_id)

    with transaction.atomic():
        updated = EInvoice.objects.filter(pk=einv_id, created_by=tenant, version=snapshot_version).update(
            status='cancelled',
            cancelled_at=timezone.now(),
            cancel_reason=payload['CnlRem'][:255],
            version=F('version') + 1,
            updated_at=timezone.now(),
        )
        if not updated:
            raise OptimisticLockError('Concurrent modification detected while cancelling e-Invoice.')
        return EInvoice.objects.get(pk=einv_id)


def clear_demo_records(tenant) -> dict[str, int]:
    from .models import PeriOneUsageLog
    with transaction.atomic():
        ewb_deleted, _ = EWayBill.objects.filter(created_by=tenant, is_demo=True).delete()
        einv_deleted, _ = EInvoice.objects.filter(created_by=tenant, is_demo=True).delete()
        logs_deleted, _ = PeriOneUsageLog.objects.filter(tenant=tenant, is_demo=True).delete()
    return {
        'eway_bills_deleted': ewb_deleted,
        'einvoices_deleted': einv_deleted,
        'usage_logs_deleted': logs_deleted,
    }
