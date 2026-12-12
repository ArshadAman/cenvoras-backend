"""Business logic for e-Way Bill, e-Way Challan, and e-Invoice with optimistic locking & zero N+1."""
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from billing.models import SalesInvoice
from billing.models_sidecar import DeliveryChallan, EInvoice, EWayBill
from inventory.models import StockTransfer

from .client import PeriOneAPIError
from .gateway import PeriOneGateway


class OptimisticLockError(Exception):
    """Raised when a stale version is supplied on a concurrent update."""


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


def _state_code(val: Any, fallback: str = '29') -> int:
    text = str(val or '').strip()
    if len(text) >= 2 and text[:2].isdigit():
        return int(text[:2])
    return int(fallback)


def _build_invoice_ewb_payload(invoice: SalesInvoice, tenant, transport: dict[str, Any], from_gstin: str) -> dict[str, Any]:
    customer = invoice.customer
    from_state = _state_code(from_gstin[:2] if from_gstin else getattr(tenant, 'state', '29'))
    to_gstin = (customer.gstin if customer and customer.gstin else 'URP').strip() or 'URP'
    to_state = _state_code(to_gstin[:2] if to_gstin != 'URP' else invoice.place_of_supply, str(from_state))
    items = list(invoice.items.all())
    item_list = []
    total_taxable = Decimal('0.00')
    total_tax = Decimal('0.00')
    for it in items:
        tax = Decimal(str(getattr(it, 'tax', 0) or 0))
        amount = Decimal(str(getattr(it, 'amount', 0) or 0))
        taxable = max(Decimal('0.00'), amount - tax)
        total_taxable += taxable
        total_tax += tax
        rate = float(getattr(getattr(it, 'product', None), 'tax', 0) or 0)
        is_inter = from_state != to_state
        item_list.append({
            'productName': (getattr(getattr(it, 'product', None), 'name', '') or 'Item')[:100],
            'productDesc': (getattr(getattr(it, 'product', None), 'name', '') or 'Item')[:100],
            'hsnCode': int(''.join(ch for ch in str(getattr(it, 'hsn_sac_code', '') or getattr(getattr(it, 'product', None), 'hsn_sac_code', '') or '1001') if ch.isdigit())[:8] or '1001'),
            'quantity': float(getattr(it, 'quantity', 1) or 1),
            'qtyUnit': str(getattr(it, 'unit', '') or 'NOS')[:10].upper(),
            'cgstRate': 0 if is_inter else round(rate / 2, 2),
            'sgstRate': 0 if is_inter else round(rate / 2, 2),
            'igstRate': rate if is_inter else 0,
            'cessRate': 0,
            'cessNonadvol': 0,
            'taxableAmount': float(taxable),
        })
    is_inter = from_state != to_state
    return {
        'supplyType': 'O',
        'subSupplyType': str(transport.get('sub_supply_type') or '1'),
        'subSupplyDesc': str(transport.get('sub_supply_desc') or ''),
        'docType': 'INV',
        'docNo': invoice.invoice_number,
        'docDate': invoice.invoice_date.strftime('%d/%m/%Y'),
        'fromGstin': from_gstin,
        'fromTrdName': (getattr(tenant, 'business_name', '') or getattr(tenant, 'username', 'Business'))[:100],
        'fromAddr1': (getattr(tenant, 'business_address', '') or 'Main Road')[:100],
        'fromAddr2': '',
        'fromPlace': (getattr(tenant, 'state', '') or 'Bengaluru')[:50],
        'fromPincode': int(transport.get('from_pincode') or 560001),
        'actFromStateCode': from_state,
        'fromStateCode': from_state,
        'toGstin': to_gstin,
        'toTrdName': (invoice.customer_name or (customer.name if customer else 'Customer'))[:100],
        'toAddr1': (customer.address if customer and customer.address else 'Customer Address')[:100],
        'toAddr2': '',
        'toPlace': (invoice.place_of_supply or 'Destination')[:50],
        'toPincode': int(transport.get('to_pincode') or 560001),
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
        'transporterId': str(transport.get('transporter_id') or ''),
        'transporterName': str(transport.get('transporter_name') or 'SELF'),
        'transDocNo': str(transport.get('trans_doc_no') or ''),
        'transMode': str(transport.get('trans_mode') or '1'),
        'transDistance': int(transport.get('distance_km') or 10),
        'transDocDate': str(transport.get('trans_doc_date') or invoice.invoice_date.strftime('%d/%m/%Y')),
        'vehicleNo': str(transport.get('vehicle_no') or ''),
        'vehicleType': str(transport.get('vehicle_type') or 'R'),
        'itemList': item_list or [{
            'productName': 'Goods',
            'productDesc': 'Goods',
            'hsnCode': 1001,
            'quantity': 1,
            'qtyUnit': 'NOS',
            'cgstRate': 9,
            'sgstRate': 9,
            'igstRate': 0,
            'cessRate': 0,
            'cessNonadvol': 0,
            'taxableAmount': float(invoice.total_amount),
        }],
    }


def _build_challan_ewb_payload(challan: DeliveryChallan, tenant, transport: dict[str, Any], from_gstin: str) -> dict[str, Any]:
    customer = getattr(challan, 'customer', None)
    from_state = _state_code(from_gstin[:2] if from_gstin else getattr(tenant, 'state', '29'))
    to_gstin = (customer.gstin if customer and customer.gstin else 'URP').strip() or 'URP'
    to_state = _state_code(to_gstin[:2] if to_gstin != 'URP' else from_state, str(from_state))
    total_val = float(getattr(challan, 'total_amount', 0) or 0)
    doc_date = getattr(challan, 'date', None) or timezone.now().date()
    return {
        'supplyType': 'O',
        'subSupplyType': str(transport.get('sub_supply_type') or '4'),  # Job Work / Challan default
        'subSupplyDesc': str(transport.get('sub_supply_desc') or 'Delivery Challan Movement'),
        'docType': 'CHL',
        'docNo': challan.challan_number,
        'docDate': doc_date.strftime('%d/%m/%Y'),
        'fromGstin': from_gstin,
        'fromTrdName': (getattr(tenant, 'business_name', '') or getattr(tenant, 'username', 'Business'))[:100],
        'fromAddr1': (getattr(tenant, 'business_address', '') or 'Warehouse Address')[:100],
        'fromAddr2': '',
        'fromPlace': (getattr(tenant, 'state', '') or 'Bengaluru')[:50],
        'fromPincode': int(transport.get('from_pincode') or 560001),
        'actFromStateCode': from_state,
        'fromStateCode': from_state,
        'toGstin': to_gstin,
        'toTrdName': (getattr(challan, 'customer_name', '') or (customer.name if customer else 'Consignee'))[:100],
        'toAddr1': (getattr(customer, 'address', '') or 'Destination Address')[:100],
        'toAddr2': '',
        'toPlace': 'Destination',
        'toPincode': int(transport.get('to_pincode') or 560001),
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
        'transporterId': str(transport.get('transporter_id') or ''),
        'transporterName': str(transport.get('transporter_name') or 'SELF'),
        'transDocNo': str(transport.get('trans_doc_no') or ''),
        'transMode': str(transport.get('trans_mode') or '1'),
        'transDistance': int(transport.get('distance_km') or 10),
        'transDocDate': str(transport.get('trans_doc_date') or doc_date.strftime('%d/%m/%Y')),
        'vehicleNo': str(transport.get('vehicle_no') or ''),
        'vehicleType': str(transport.get('vehicle_type') or 'R'),
        'itemList': [
            {
                'productName': (getattr(getattr(it, 'product', None), 'name', '') or 'Goods')[:100],
                'productDesc': (getattr(getattr(it, 'product', None), 'name', '') or 'Goods')[:100],
                'hsnCode': 1001,
                'quantity': float(getattr(it, 'quantity', 1) or 1),
                'qtyUnit': str(getattr(it, 'unit', '') or 'NOS')[:10].upper(),
                'cgstRate': 0,
                'sgstRate': 0,
                'igstRate': 0,
                'cessRate': 0,
                'cessNonadvol': 0,
                'taxableAmount': float(getattr(it, 'amount', 0) or total_val),
            }
            for it in challan.items.all()
        ] or [{
            'productName': 'Challan Goods',
            'productDesc': 'Challan Goods',
            'hsnCode': 1001,
            'quantity': 1,
            'qtyUnit': 'NOS',
            'cgstRate': 0,
            'sgstRate': 0,
            'igstRate': 0,
            'cessRate': 0,
            'cessNonadvol': 0,
            'taxableAmount': total_val,
        }],
    }


def _build_transfer_ewb_payload(transfer: StockTransfer, tenant, transport: dict[str, Any], from_gstin: str) -> dict[str, Any]:
    from_state = _state_code(from_gstin[:2] if from_gstin else '29')
    doc_date = getattr(transfer, 'transfer_date', None) or timezone.now().date()
    if hasattr(doc_date, 'date'):
        doc_date = doc_date.date()
    total_val = float(getattr(transfer, 'total_value', 0) or 0)
    return {
        'supplyType': 'O',
        'subSupplyType': '5',  # For Own Use / Branch Transfer
        'subSupplyDesc': 'Warehouse Stock Transfer',
        'docType': 'CHL',
        'docNo': str(getattr(transfer, 'transfer_number', '') or transfer.id)[:16],
        'docDate': doc_date.strftime('%d/%m/%Y'),
        'fromGstin': from_gstin,
        'fromTrdName': (getattr(getattr(transfer, 'source_warehouse', None), 'name', '') or 'Source Warehouse')[:100],
        'fromAddr1': (getattr(getattr(transfer, 'source_warehouse', None), 'address', '') or 'Source Address')[:100],
        'fromAddr2': '',
        'fromPlace': 'Source',
        'fromPincode': int(transport.get('from_pincode') or 560001),
        'actFromStateCode': from_state,
        'fromStateCode': from_state,
        'toGstin': from_gstin,
        'toTrdName': (getattr(getattr(transfer, 'destination_warehouse', None), 'name', '') or 'Destination Warehouse')[:100],
        'toAddr1': (getattr(getattr(transfer, 'destination_warehouse', None), 'address', '') or 'Destination Address')[:100],
        'toAddr2': '',
        'toPlace': 'Destination',
        'toPincode': int(transport.get('to_pincode') or 560001),
        'actToStateCode': from_state,
        'toStateCode': from_state,
        'transactionType': 1,
        'otherValue': 0,
        'totalValue': total_val,
        'cgstValue': 0,
        'sgstValue': 0,
        'igstValue': 0,
        'cessValue': 0,
        'cessNonAdvolValue': 0,
        'totInvValue': total_val,
        'transporterId': str(transport.get('transporter_id') or ''),
        'transporterName': str(transport.get('transporter_name') or 'SELF'),
        'transDocNo': str(transport.get('trans_doc_no') or ''),
        'transMode': str(transport.get('trans_mode') or '1'),
        'transDistance': int(transport.get('distance_km') or 15),
        'transDocDate': str(transport.get('trans_doc_date') or doc_date.strftime('%d/%m/%Y')),
        'vehicleNo': str(transport.get('vehicle_no') or ''),
        'vehicleType': str(transport.get('vehicle_type') or 'R'),
        'itemList': [{
            'productName': (getattr(getattr(transfer, 'product', None), 'name', '') or 'Transferred Stock')[:100],
            'productDesc': (getattr(getattr(transfer, 'product', None), 'name', '') or 'Transferred Stock')[:100],
            'hsnCode': 1001,
            'quantity': float(getattr(transfer, 'quantity', 1) or 1),
            'qtyUnit': 'NOS',
            'cgstRate': 0,
            'sgstRate': 0,
            'igstRate': 0,
            'cessRate': 0,
            'cessNonadvol': 0,
            'taxableAmount': total_val,
        }],
    }


def generate_eway_bill_for_document(
    tenant,
    *,
    invoice_id: Optional[str] = None,
    challan_id: Optional[str] = None,
    transfer_id: Optional[str] = None,
    transport: Optional[dict[str, Any]] = None,
    idempotency_key: str = '',
) -> tuple[EWayBill, bool]:
    """Generate E-Way Bill / e-Way Challan atomically with idempotency & zero N+1."""
    transport = transport or {}
    gw = PeriOneGateway(tenant)
    cfg = gw.get_or_create_config()
    creds = gw.resolve_credentials('eway', cfg)
    is_demo = cfg.mode != 'live'

    if sum(bool(x) for x in (invoice_id, challan_id, transfer_id)) != 1:
        raise ValueError('Provide exactly one of invoice_id, challan_id, or transfer_id.')

    if invoice_id:
        doc_kind, doc_id = 'INV', str(invoice_id)
    elif challan_id:
        doc_kind, doc_id = 'CHL', str(challan_id)
    else:
        doc_kind, doc_id = 'TRF', str(transfer_id)

    idem = idempotency_key or f'{tenant.id}:{doc_kind}:{doc_id}:gen_ewb'

    with transaction.atomic():
        existing = (
            EWayBill.objects.select_for_update()
            .filter(created_by=tenant, idempotency_key=idem, status='generated')
            .first()
        )
        if existing:
            return existing, False

        invoice = challan = transfer = None
        if invoice_id:
            invoice = (
                SalesInvoice.objects.select_related('customer')
                .prefetch_related('items__product')
                .get(pk=invoice_id, created_by=tenant)
            )
            payload = _build_invoice_ewb_payload(invoice, tenant, transport, creds.gstin)
            ref_model, ref_id = 'SalesInvoice', invoice.id
        elif challan_id:
            challan = (
                DeliveryChallan.objects.select_related('customer')
                .prefetch_related('items__product')
                .get(pk=challan_id, created_by=tenant)
            )
            payload = _build_challan_ewb_payload(challan, tenant, transport, creds.gstin)
            ref_model, ref_id = 'DeliveryChallan', challan.id
        else:
            transfer = (
                StockTransfer.objects.select_related('source_warehouse', 'destination_warehouse', 'product')
                .get(pk=transfer_id, created_by=tenant)
            )
            payload = _build_transfer_ewb_payload(transfer, tenant, transport, creds.gstin)
            ref_model, ref_id = 'StockTransfer', transfer.id

        res = gw.generate_eway_bill(
            payload,
            idempotency_key=idem,
            reference_model=ref_model,
            reference_id=ref_id,
        )
        ewb_no = str(res.get('ewayBillNo') or (res.get('data') or {}).get('ewayBillNo') or '')
        gen_dt = _parse_perione_dt(res.get('ewayBillDate')) or timezone.now()
        valid_dt = _parse_perione_dt(res.get('validUpto')) or (gen_dt + timedelta(days=1))

        ewb = EWayBill.objects.create(
            invoice=invoice,
            delivery_challan=challan,
            stock_transfer=transfer,
            eway_bill_number=ewb_no,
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
            is_demo=is_demo,
            idempotency_key=idem,
            version=1,
            generated_at=gen_dt,
            valid_until=valid_dt,
            status='generated',
            raw_response=res,
            created_by=tenant,
        )
        return ewb, True


def update_eway_bill_part_b(tenant, ewb_id: str, data: dict[str, Any], expected_version: Optional[int] = None) -> EWayBill:
    with transaction.atomic():
        ewb = EWayBill.objects.select_for_update().get(pk=ewb_id, created_by=tenant)
        if expected_version is not None and ewb.version != int(expected_version):
            raise OptimisticLockError('E-Way Bill was modified by another request. Refresh and retry.')
        if ewb.status != 'generated':
            raise PeriOneAPIError(f'Cannot update Part-B when status is "{ewb.status}".', status_code=400)

        payload = {
            'ewbNo': ewb.eway_bill_number,
            'vehicleNo': data.get('vehicle_no', ewb.vehicle_number),
            'fromPlace': data.get('from_place', 'Bengaluru'),
            'fromState': int(data.get('from_state') or 29),
            'reasonCode': str(data.get('reason_code') or '1'),
            'reasonRem': str(data.get('reason_rem') or 'Vehicle changed'),
            'transDocNo': data.get('trans_doc_no', ewb.trans_doc_no),
            'transDocDate': data.get('trans_doc_date', ewb.trans_doc_date),
            'transMode': str(data.get('trans_mode') or ewb.trans_mode or '1'),
        }
        gw = PeriOneGateway(tenant)
        res = gw.update_part_b(payload, reference_model='EWayBill', reference_id=ewb.id)
        valid_dt = _parse_perione_dt(res.get('validUpto')) or ewb.valid_until

        updated = EWayBill.objects.filter(pk=ewb.pk, version=ewb.version).update(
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
        ewb.refresh_from_db()
        return ewb


def extend_eway_bill_validity(tenant, ewb_id: str, data: dict[str, Any], expected_version: Optional[int] = None) -> EWayBill:
    with transaction.atomic():
        ewb = EWayBill.objects.select_for_update().get(pk=ewb_id, created_by=tenant)
        if expected_version is not None and ewb.version != int(expected_version):
            raise OptimisticLockError('E-Way Bill was modified by another request. Refresh and retry.')
        if ewb.status != 'generated':
            raise PeriOneAPIError(f'Cannot extend validity when status is "{ewb.status}".', status_code=400)

        payload = {
            'ewbNo': ewb.eway_bill_number,
            'vehicleNo': data.get('vehicle_no', ewb.vehicle_number),
            'fromPlace': data.get('from_place', 'Bengaluru'),
            'fromStateCode': int(data.get('from_state') or 29),
            'remainingDistance': int(data.get('remaining_distance') or 100),
            'transDocNo': data.get('trans_doc_no', ewb.trans_doc_no),
            'transDocDate': data.get('trans_doc_date', ewb.trans_doc_date),
            'transMode': str(data.get('trans_mode') or ewb.trans_mode or '1'),
            'extnRsnCode': int(data.get('reason_code') or 1),
            'extnRemarks': str(data.get('remarks') or 'Transit delay'),
            'fromPincode': int(data.get('from_pincode') or 560001),
            'consignmentStatus': 'M',
            'transitType': '',
        }
        gw = PeriOneGateway(tenant)
        res = gw.extend_eway_validity(payload, reference_model='EWayBill', reference_id=ewb.id)
        valid_dt = _parse_perione_dt(res.get('validUpto')) or (ewb.valid_until + timedelta(days=1) if ewb.valid_until else timezone.now() + timedelta(days=1))

        updated = EWayBill.objects.filter(pk=ewb.pk, version=ewb.version).update(
            valid_until=valid_dt,
            raw_response={**(ewb.raw_response or {}), 'last_extend': res},
            version=F('version') + 1,
            updated_at=timezone.now(),
        )
        if not updated:
            raise OptimisticLockError('Concurrent modification detected while extending validity.')
        ewb.refresh_from_db()
        return ewb


def cancel_eway_bill(tenant, ewb_id: str, data: dict[str, Any], expected_version: Optional[int] = None) -> EWayBill:
    with transaction.atomic():
        ewb = EWayBill.objects.select_for_update().get(pk=ewb_id, created_by=tenant)
        if expected_version is not None and ewb.version != int(expected_version):
            raise OptimisticLockError('E-Way Bill was modified by another request. Refresh and retry.')
        if ewb.status == 'cancelled':
            return ewb

        payload = {
            'ewbNo': ewb.eway_bill_number,
            'cancelRsnCode': int(data.get('reason_code') or 2),
            'cancelRmrk': str(data.get('remarks') or 'Cancelled by user'),
        }
        gw = PeriOneGateway(tenant)
        res = gw.cancel_eway_bill(payload, reference_model='EWayBill', reference_id=ewb.id)

        updated = EWayBill.objects.filter(pk=ewb.pk, version=ewb.version).update(
            status='cancelled',
            cancelled_at=timezone.now(),
            cancel_reason=payload['cancelRmrk'][:255],
            raw_response={**(ewb.raw_response or {}), 'cancel': res},
            version=F('version') + 1,
            updated_at=timezone.now(),
        )
        if not updated:
            raise OptimisticLockError('Concurrent modification detected while cancelling E-Way Bill.')
        ewb.refresh_from_db()
        return ewb


def generate_einvoice_for_invoice(tenant, invoice_id: str, idempotency_key: str = '') -> tuple[EInvoice, bool]:
    idem = idempotency_key or f'{tenant.id}:EINV:{invoice_id}:generate'
    gw = PeriOneGateway(tenant)
    cfg = gw.get_or_create_config()
    creds = gw.resolve_credentials('einvoice', cfg)
    is_demo = cfg.mode != 'live'

    with transaction.atomic():
        existing = (
            EInvoice.objects.select_for_update()
            .filter(created_by=tenant, idempotency_key=idem, status='generated')
            .first()
        )
        if existing:
            return existing, False

        invoice = (
            SalesInvoice.objects.select_related('customer')
            .prefetch_related('items__product')
            .get(pk=invoice_id, created_by=tenant)
        )
        payload = {
            'Version': '1.1',
            'TranDtls': {
                'TaxSch': 'GST',
                'SupTyp': 'B2B' if (invoice.customer and invoice.customer.gstin) else 'B2C',
                'RegRev': 'N',
            },
            'DocDtls': {
                'Typ': 'INV',
                'No': invoice.invoice_number,
                'Dt': invoice.invoice_date.strftime('%d/%m/%Y'),
            },
            'SellerDtls': {
                'Gstin': creds.gstin,
                'LglNm': getattr(tenant, 'business_name', '') or tenant.username,
                'Addr1': (getattr(tenant, 'business_address', '') or 'Main Road')[:100],
                'Loc': getattr(tenant, 'state', '') or 'Bengaluru',
                'Pin': 560001,
                'Stcd': str(_state_code(creds.gstin[:2])),
            },
            'BuyerDtls': {
                'Gstin': (invoice.customer.gstin if invoice.customer and invoice.customer.gstin else 'URP'),
                'LglNm': invoice.customer_name or 'Customer',
                'Pos': str(_state_code(invoice.place_of_supply or creds.gstin[:2])),
                'Addr1': (invoice.customer.address if invoice.customer and invoice.customer.address else 'Address')[:100],
                'Loc': invoice.place_of_supply or 'Destination',
                'Pin': 560001,
                'Stcd': str(_state_code(invoice.place_of_supply or creds.gstin[:2])),
            },
            'ValDtls': {
                'TotInvVal': float(invoice.total_amount),
            },
            'ItemList': [
                {
                    'SlNo': str(idx),
                    'PrdDesc': (it.product.name if it.product else 'Item')[:100],
                    'HsnCd': str(it.hsn_sac_code or (it.product.hsn_sac_code if it.product else '') or '1001'),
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
        res = gw.generate_einvoice(payload, idempotency_key=idem, reference_model='SalesInvoice', reference_id=invoice.id)
        data = res.get('data') or res.get('Data') or res
        einv = EInvoice.objects.create(
            invoice=invoice,
            irn=str(data.get('Irn') or data.get('irn') or ''),
            ack_number=str(data.get('AckNo') or data.get('ack_no') or ''),
            ack_date=_parse_perione_dt(data.get('AckDt')) or timezone.now(),
            signed_invoice=data.get('SignedInvoice') or payload,
            qr_code_data=str(data.get('SignedQRCode') or ''),
            is_demo=is_demo,
            idempotency_key=idem,
            version=1,
            status='generated',
            created_by=tenant,
        )
        return einv, True


def cancel_einvoice(tenant, einv_id: str, data: dict[str, Any], expected_version: Optional[int] = None) -> EInvoice:
    with transaction.atomic():
        einv = EInvoice.objects.select_for_update().get(pk=einv_id, created_by=tenant)
        if expected_version is not None and einv.version != int(expected_version):
            raise OptimisticLockError('e-Invoice was modified by another request. Refresh and retry.')
        if einv.status == 'cancelled':
            return einv
        gw = PeriOneGateway(tenant)
        gw.cancel_einvoice(
            {
                'Irn': einv.irn,
                'CnlRsn': str(data.get('reason_code') or '1'),
                'CnlRem': str(data.get('remarks') or 'Cancelled by user'),
            },
            reference_model='EInvoice',
            reference_id=einv.id,
        )
        updated = EInvoice.objects.filter(pk=einv.pk, version=einv.version).update(
            status='cancelled',
            cancelled_at=timezone.now(),
            cancel_reason=str(data.get('remarks') or 'Cancelled by user')[:255],
            version=F('version') + 1,
            updated_at=timezone.now(),
        )
        if not updated:
            raise OptimisticLockError('Concurrent modification detected while cancelling e-Invoice.')
        einv.refresh_from_db()
        return einv


def run_sample_walkthrough(tenant) -> dict[str, Any]:
    """1-click Sandbox Demo Mode walkthrough so users can test EWB without a ₹50k+ invoice."""
    gw = PeriOneGateway(tenant)
    cfg = gw.get_or_create_config()
    creds = gw.resolve_credentials('eway', cfg)
    sample_doc_no = f'DEMO-{timezone.now().strftime("%m%d%H%M%S")}'
    payload = {
        'supplyType': 'O',
        'subSupplyType': '1',
        'subSupplyDesc': 'Sandbox Training Walkthrough',
        'docType': 'INV',
        'docNo': sample_doc_no,
        'docDate': timezone.now().strftime('%d/%m/%Y'),
        'fromGstin': creds.gstin,
        'fromTrdName': getattr(tenant, 'business_name', '') or 'Cenvora Demo Business',
        'fromAddr1': 'MG Road Demo Plaza',
        'fromAddr2': '',
        'fromPlace': 'Bengaluru',
        'fromPincode': 560001,
        'actFromStateCode': 29,
        'fromStateCode': 29,
        'toGstin': '01AARFB4347G004',
        'toTrdName': 'Sample Interstate Buyer',
        'toAddr1': 'Residency Road',
        'toAddr2': '',
        'toPlace': 'Jammu',
        'toPincode': 180001,
        'actToStateCode': 1,
        'toStateCode': 1,
        'transactionType': 1,
        'otherValue': 0,
        'totalValue': 60000,
        'cgstValue': 0,
        'sgstValue': 0,
        'igstValue': 10800,
        'cessValue': 0,
        'cessNonAdvolValue': 0,
        'totInvValue': 70800,
        'transporterId': creds.gstin,
        'transporterName': 'SELF',
        'transDocNo': '',
        'transMode': '1',
        'transDistance': 240,
        'transDocDate': timezone.now().strftime('%d/%m/%Y'),
        'vehicleNo': 'KA01AB1234',
        'vehicleType': 'R',
        'itemList': [{
            'productName': 'Demo Electronic Assembly',
            'productDesc': 'Sample item for Sandbox training',
            'hsnCode': 8544,
            'quantity': 10,
            'qtyUnit': 'NOS',
            'cgstRate': 0,
            'sgstRate': 0,
            'igstRate': 18,
            'cessRate': 0,
            'cessNonadvol': 0,
            'taxableAmount': 60000,
        }],
    }
    res = gw.generate_eway_bill(payload, reference_model='DemoWalkthrough', reference_id=sample_doc_no)
    ewb_no = str(res.get('ewayBillNo') or '')
    gen_dt = _parse_perione_dt(res.get('ewayBillDate')) or timezone.now()
    valid_dt = _parse_perione_dt(res.get('validUpto')) or (gen_dt + timedelta(days=2))
    ewb = EWayBill.objects.create(
        eway_bill_number=ewb_no,
        doc_type='INV',
        supply_type='O',
        sub_supply_type='1',
        vehicle_number='KA01AB1234',
        vehicle_type='R',
        trans_mode='1',
        transporter_name='SELF',
        transporter_id=creds.gstin,
        distance_km=240,
        is_demo=True,
        idempotency_key=f'{tenant.id}:DEMO:{sample_doc_no}',
        version=1,
        generated_at=gen_dt,
        valid_until=valid_dt,
        status='generated',
        raw_response=res,
        created_by=tenant,
    )
    return {
        'ewb': ewb,
        'simulated': bool((res.get('_meta') or {}).get('simulated')),
        'sample_doc_no': sample_doc_no,
    }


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
