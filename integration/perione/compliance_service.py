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

from billing.models import PurchaseBill, SalesInvoice
from billing.models_returns import CreditNote, DebitNote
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


def _infer_gst_rate(taxable: Decimal, tax: Decimal, fallback_rate: Decimal = Decimal('0')) -> Decimal:
    """Derive the line item GST rate from the document snapshot rather than mutable product.tax."""
    if taxable > Decimal('0') and tax > Decimal('0'):
        return ((tax * Decimal('100')) / taxable).quantize(Decimal('0.01'))
    if taxable > Decimal('0') and tax == Decimal('0'):
        return Decimal('0.00')
    return Decimal(str(fallback_rate or 0)).quantize(Decimal('0.01'))


def _resolve_doc_kwargs(
    *,
    invoice_id: Optional[str] = None,
    challan_id: Optional[str] = None,
    transfer_id: Optional[str] = None,
    credit_note_id: Optional[str] = None,
    debit_note_id: Optional[str] = None,
    purchase_bill_id: Optional[str] = None,
) -> tuple[str, str, dict[str, Any]]:
    pairs = [
        ('INV', invoice_id, 'invoice_id'),
        ('CHL', challan_id, 'delivery_challan_id'),
        ('TRF', transfer_id, 'stock_transfer_id'),
        ('CRN', credit_note_id, 'credit_note_id'),
        ('DBN', debit_note_id, 'debit_note_id'),
        ('PB', purchase_bill_id, 'purchase_bill_id'),
    ]
    provided = [(k, v, fk) for k, v, fk in pairs if v]
    if len(provided) != 1:
        raise ValueError('Provide exactly one of invoice_id, challan_id, transfer_id, credit_note_id, debit_note_id, or purchase_bill_id.')
    kind, val, fk = provided[0]
    return kind, str(val), {fk: val}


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
    if doc_kind == 'CRN':
        return (
            CreditNote.objects.select_related('customer', 'warehouse')
            .prefetch_related('items__product')
            .get(pk=doc_id, created_by=tenant)
        )
    if doc_kind == 'DBN':
        return (
            DebitNote.objects.select_related('warehouse')
            .prefetch_related('items__product')
            .get(pk=doc_id, created_by=tenant)
        )
    if doc_kind == 'PB':
        return (
            PurchaseBill.objects.select_related('vendor', 'warehouse')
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
        rate = float(_infer_gst_rate(taxable, tax, Decimal(str(getattr(getattr(it, 'product', None), 'tax', 0) or 0))))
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

    tx_type = int(transport.get('transaction_type') or 1)
    if tx_type not in (1, 2, 3, 4):
        tx_type = 1
    supply_type = str(transport.get('supply_type') or 'O').upper()
    if supply_type not in ('O', 'I'):
        supply_type = 'O'

    return {
        'supplyType': supply_type,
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
        'actFromStateCode': _state_code(transport.get('act_from_state_code')) or from_state,
        'fromStateCode': from_state,
        'toGstin': to_gstin,
        'toTrdName': (invoice.customer_name or (customer.name if customer else ''))[:100],
        'toAddr1': (customer.address if customer and customer.address else '')[:100],
        'toAddr2': '',
        'toPlace': (invoice.place_of_supply or '')[:50],
        'toPincode': to_pin,
        'actToStateCode': _state_code(transport.get('act_to_state_code')) or to_state,
        'toStateCode': to_state,
        'transactionType': tx_type,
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
    is_inter = from_state != to_state
    total_val = Decimal(str(getattr(challan, 'total_amount', 0) or 0)).quantize(Decimal('0.01'))
    doc_date = getattr(challan, 'date', None) or timezone.now().date()

    item_list = []
    total_taxable = Decimal('0.00')
    total_tax = Decimal('0.00')
    for it in challan.items.all():
        line_tax = Decimal(str(getattr(it, 'tax', 0) or 0))
        line_amt = Decimal(str(getattr(it, 'amount', 0) or 0))
        taxable = max(Decimal('0.00'), line_amt - line_tax)
        total_taxable += taxable
        total_tax += line_tax
        rate = float(_infer_gst_rate(taxable, line_tax, Decimal(str(getattr(getattr(it, 'product', None), 'tax', 0) or 0))))
        hsn = _digits_only(getattr(it, 'hsn_sac_code', '') or getattr(getattr(it, 'product', None), 'hsn_sac_code', ''))
        item_list.append({
            'productName': (getattr(getattr(it, 'product', None), 'name', '') or 'Goods')[:100],
            'productDesc': (getattr(getattr(it, 'product', None), 'name', '') or 'Goods')[:100],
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
        'totalValue': float(total_taxable),
        'cgstValue': 0 if is_inter else round(float(total_tax) / 2, 2),
        'sgstValue': 0 if is_inter else round(float(total_tax) / 2, 2),
        'igstValue': round(float(total_tax), 2) if is_inter else 0,
        'cessValue': 0,
        'cessNonAdvolValue': 0,
        'totInvValue': float(total_val),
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
    to_gstin = str(transport.get('to_gstin') or getattr(dst, 'gstin', '') or from_gstin).strip().upper()
    to_state = _state_code(to_gstin[:2] if to_gstin and to_gstin != from_gstin else getattr(dst, 'state', '')) or from_state
    is_inter = from_state != to_state
    doc_date = getattr(transfer, 'transfer_date', None) or timezone.now().date()
    if hasattr(doc_date, 'date'):
        doc_date = doc_date.date()
    total_val = Decimal(str(getattr(transfer, 'total_value', 0) or 0)).quantize(Decimal('0.01'))
    prod = getattr(transfer, 'product', None)
    hsn = _digits_only(getattr(prod, 'hsn_sac_code', ''))
    gst_rate = Decimal(str(getattr(prod, 'tax', 0) or 0)) if is_inter else Decimal('0')
    igst_val = (total_val * gst_rate / Decimal('100')).quantize(Decimal('0.01')) if is_inter else Decimal('0.00')

    return {
        'supplyType': 'O',
        'subSupplyType': '5' if not is_inter else '1',
        'subSupplyDesc': 'Warehouse Stock Transfer' if not is_inter else 'Inter-State Branch Transfer',
        'docType': 'CHL' if not is_inter else 'INV',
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
        'toGstin': to_gstin,
        'toTrdName': (getattr(dst, 'name', '') or '')[:100],
        'toAddr1': (getattr(dst, 'address', '') or '')[:100],
        'toAddr2': '',
        'toPlace': (getattr(dst, 'state', '') or '')[:50],
        'toPincode': to_pin,
        'actToStateCode': to_state,
        'toStateCode': to_state,
        'transactionType': 1,
        'otherValue': 0,
        'totalValue': float(total_val),
        'cgstValue': 0,
        'sgstValue': 0,
        'igstValue': float(igst_val),
        'cessValue': 0,
        'cessNonAdvolValue': 0,
        'totInvValue': float((total_val + igst_val).quantize(Decimal('0.01'))),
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
            'igstRate': float(gst_rate),
            'cessRate': 0,
            'cessNonadvol': 0,
            'taxableAmount': float(total_val),
        }],
    }


def _build_einvoice_payload(
    invoice: SalesInvoice,
    tenant,
    creds_gstin: str,
    from_pincode: str = '',
    to_pincode: str = '',
    options: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    options = options or {}
    customer = invoice.customer
    from_pin = _digits_only(from_pincode or getattr(tenant, 'pincode', ''))
    to_pin = _digits_only(to_pincode or getattr(customer, 'pincode', ''))
    from_state = _state_code(creds_gstin[:2])
    to_gstin = (customer.gstin if customer and customer.gstin else '').strip().upper()
    to_state = _state_code(to_gstin[:2] if to_gstin else invoice.place_of_supply) or from_state
    sup_typ = str(options.get('sup_typ') or 'B2B').upper()
    if sup_typ not in ('B2B', 'SEZWP', 'SEZWOP', 'EXPWP', 'EXPWOP', 'DEXP'):
        sup_typ = 'B2B'
    is_inter = (from_state != to_state) or sup_typ in ('SEZWP', 'SEZWOP', 'EXPWP', 'EXPWOP')
    reg_rev = 'Y' if (options.get('is_reverse_charge') or getattr(invoice, 'is_reverse_charge', False)) else 'N'

    item_list = []
    ass_val = Decimal('0.00')
    cgst_val = Decimal('0.00')
    sgst_val = Decimal('0.00')
    igst_val = Decimal('0.00')
    total_disc = Decimal('0.00')

    for idx, it in enumerate(invoice.items.all(), 1):
        qty = Decimal(str(getattr(it, 'quantity', 0) or 0))
        unit_price = Decimal(str(getattr(it, 'price', 0) or 0))
        discount = Decimal(str(getattr(it, 'discount', 0) or 0))
        line_tax = Decimal(str(getattr(it, 'tax', 0) or 0))
        line_total = Decimal(str(getattr(it, 'amount', 0) or 0))
        taxable = max(Decimal('0.00'), (line_total - line_tax).quantize(Decimal('0.01')))
        tot_amt = (taxable + discount).quantize(Decimal('0.01'))
        gst_rt = _infer_gst_rate(taxable, line_tax, Decimal(str(getattr(getattr(it, 'product', None), 'tax', 0) or 0)))
        hsn = _digits_only(getattr(it, 'hsn_sac_code', '') or getattr(getattr(it, 'product', None), 'hsn_sac_code', ''))
        is_service = 'Y' if hsn.startswith('99') else 'N'

        if is_inter:
            item_igst = line_tax.quantize(Decimal('0.01'))
            item_cgst = Decimal('0.00')
            item_sgst = Decimal('0.00')
        else:
            item_igst = Decimal('0.00')
            item_cgst = (line_tax / Decimal('2')).quantize(Decimal('0.01'))
            item_sgst = (line_tax - item_cgst).quantize(Decimal('0.01'))

        item_tot_val = (taxable + item_igst + item_cgst + item_sgst).quantize(Decimal('0.01'))

        ass_val += taxable
        cgst_val += item_cgst
        sgst_val += item_sgst
        igst_val += item_igst
        total_disc += discount

        item_list.append({
            'SlNo': str(idx),
            'PrdDesc': (it.product.name if it.product else 'Item')[:100],
            'IsServc': is_service,
            'HsnCd': hsn,
            'Qty': float(qty),
            'Unit': (it.unit or 'NOS')[:8].upper(),
            'UnitPrice': float(unit_price),
            'TotAmt': float(tot_amt),
            'Discount': float(discount.quantize(Decimal('0.01'))),
            'AssAmt': float(taxable),
            'GstRt': float(gst_rt),
            'IgstAmt': float(item_igst),
            'CgstAmt': float(item_cgst),
            'SgstAmt': float(item_sgst),
            'CesRt': 0,
            'CesAmt': 0,
            'CesNonAdvlAmt': 0,
            'StateCesRt': 0,
            'StateCesAmt': 0,
            'StateCesNonAdvlAmt': 0,
            'OthChrg': 0,
            'TotItemVal': float(item_tot_val),
        })

    tot_inv_val = Decimal(str(invoice.total_amount or 0)).quantize(Decimal('0.01'))
    round_off = Decimal(str(getattr(invoice, 'round_off', 0) or 0)).quantize(Decimal('0.01'))
    computed_total = ass_val + cgst_val + sgst_val + igst_val + round_off
    oth_chrg = max(Decimal('0.00'), (tot_inv_val - computed_total).quantize(Decimal('0.01')))

    payload: dict[str, Any] = {
        'Version': '1.1',
        'TranDtls': {'TaxSch': 'GST', 'SupTyp': sup_typ, 'RegRev': reg_rev},
        'DocDtls': {
            'Typ': str(options.get('doc_typ') or 'INV').upper(),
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
        'ValDtls': {
            'AssVal': float(ass_val),
            'CgstVal': float(cgst_val),
            'SgstVal': float(sgst_val),
            'IgstVal': float(igst_val),
            'CesVal': 0,
            'StCesVal': 0,
            'Discount': float(total_disc.quantize(Decimal('0.01'))),
            'OthChrg': float(oth_chrg),
            'RndOffAmt': float(round_off),
            'TotInvVal': float(tot_inv_val),
        },
        'ItemList': item_list,
    }
    if options.get('dispatch_details'):
        payload['DispDtls'] = options['dispatch_details']
    if options.get('ship_details'):
        payload['ShipDtls'] = options['ship_details']
    if options.get('export_details') and sup_typ in ('EXPWP', 'EXPWOP'):
        payload['ExpDtls'] = options['export_details']
    return payload


def _build_return_or_inward_ewb_payload(doc, doc_kind: str, tenant, transport: dict[str, Any], from_gstin: str) -> dict[str, Any]:
    """Build E-Way Bill payload for Credit Note (inward return), Debit Note (outward return), or Purchase Bill (inward)."""
    is_inward = doc_kind in ('CRN', 'PB')
    wh = getattr(doc, 'warehouse', None)
    tenant_pin = str(getattr(wh, 'pincode', '') or getattr(tenant, 'pincode', '') or '').strip()
    tenant_state = _state_code(from_gstin[:2] if from_gstin else getattr(tenant, 'state', ''))

    if doc_kind == 'CRN':
        party = getattr(doc, 'customer', None)
        party_gstin = (getattr(party, 'gstin', '') or 'URP').strip().upper() or 'URP'
        party_name = (getattr(party, 'name', '') or '')[:100]
        party_addr = (getattr(party, 'address', '') or '')[:100]
        party_pin = str(transport.get('from_pincode') or getattr(party, 'pincode', '') or '').strip()
        party_state = _state_code(party_gstin[:2] if party_gstin != 'URP' else getattr(party, 'state', '')) or tenant_state
        doc_no = doc.credit_note_number
        doc_date = doc.date
        ewb_doc_type = 'OTH'
        sub_supply_type = str(transport.get('sub_supply_type') or '6')  # 6=Sales Return
    elif doc_kind == 'DBN':
        party_gstin = (getattr(doc, 'vendor_gstin', '') or 'URP').strip().upper() or 'URP'
        party_name = (getattr(doc, 'vendor_name', '') or '')[:100]
        party_addr = ''
        party_pin = str(transport.get('to_pincode') or '').strip()
        party_state = _state_code(party_gstin[:2] if party_gstin != 'URP' else '') or tenant_state
        doc_no = doc.debit_note_number
        doc_date = doc.date
        ewb_doc_type = 'OTH'
        sub_supply_type = str(transport.get('sub_supply_type') or '7')  # 7=Purchase Return
    else:  # PB (Inward Purchase Bill / RCM / Import)
        vendor = getattr(doc, 'vendor', None)
        party_gstin = (getattr(doc, 'vendor_gstin', '') or getattr(vendor, 'gstin', '') or 'URP').strip().upper() or 'URP'
        party_name = (getattr(doc, 'vendor_name', '') or getattr(vendor, 'name', '') or '')[:100]
        party_addr = (getattr(vendor, 'address', '') or '')[:100]
        party_pin = str(transport.get('from_pincode') or getattr(vendor, 'pincode', '') or '').strip()
        party_state = _state_code(party_gstin[:2] if party_gstin != 'URP' else getattr(doc, 'place_of_supply', '')) or tenant_state
        doc_no = getattr(doc, 'bill_number', '') or str(doc.id)[:16]
        doc_date = getattr(doc, 'bill_date', None) or timezone.now().date()
        ewb_doc_type = 'INV'
        sub_supply_type = str(transport.get('sub_supply_type') or '1')

    from_pin = party_pin if is_inward else str(transport.get('from_pincode') or tenant_pin).strip()
    to_pin = str(transport.get('to_pincode') or tenant_pin).strip() if is_inward else party_pin
    f_gstin, t_gstin = (party_gstin, from_gstin) if is_inward else (from_gstin, party_gstin)
    f_state, t_state = (party_state, tenant_state) if is_inward else (tenant_state, party_state)
    is_inter = f_state != t_state

    item_list = []
    total_taxable = Decimal('0.00')
    total_tax = Decimal('0.00')
    for it in doc.items.all():
        line_tax = Decimal(str(getattr(it, 'tax', 0) or 0))
        line_amt = Decimal(str(getattr(it, 'amount', 0) or 0))
        taxable = max(Decimal('0.00'), line_amt - line_tax)
        total_taxable += taxable
        total_tax += line_tax
        rate = float(_infer_gst_rate(taxable, line_tax, Decimal(str(getattr(getattr(it, 'product', None), 'tax', 0) or 0))))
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
        'supplyType': 'I' if is_inward else 'O',
        'subSupplyType': sub_supply_type,
        'subSupplyDesc': str(transport.get('sub_supply_desc') or ('Sales Return' if doc_kind == 'CRN' else 'Purchase Return' if doc_kind == 'DBN' else 'Inward Supply')),
        'docType': ewb_doc_type,
        'docNo': str(doc_no)[:16],
        'docDate': doc_date.strftime('%d/%m/%Y'),
        'fromGstin': f_gstin,
        'fromTrdName': party_name if is_inward else (getattr(tenant, 'business_name', '') or getattr(tenant, 'username', ''))[:100],
        'fromAddr1': party_addr if is_inward else (getattr(tenant, 'business_address', '') or '')[:100],
        'fromAddr2': '',
        'fromPlace': '' if is_inward else (getattr(tenant, 'city', '') or getattr(tenant, 'state', '') or '')[:50],
        'fromPincode': from_pin,
        'actFromStateCode': f_state,
        'fromStateCode': f_state,
        'toGstin': t_gstin,
        'toTrdName': (getattr(tenant, 'business_name', '') or getattr(tenant, 'username', ''))[:100] if is_inward else party_name,
        'toAddr1': (getattr(tenant, 'business_address', '') or '')[:100] if is_inward else party_addr,
        'toAddr2': '',
        'toPlace': (getattr(tenant, 'city', '') or getattr(tenant, 'state', '') or '')[:50] if is_inward else '',
        'toPincode': to_pin,
        'actToStateCode': t_state,
        'toStateCode': t_state,
        'transactionType': 1,
        'otherValue': 0,
        'totalValue': float(total_taxable),
        'cgstValue': 0 if is_inter else round(float(total_tax) / 2, 2),
        'sgstValue': 0 if is_inter else round(float(total_tax) / 2, 2),
        'igstValue': round(float(total_tax), 2) if is_inter else 0,
        'cessValue': 0,
        'cessNonAdvolValue': 0,
        'totInvValue': float(getattr(doc, 'total_amount', 0) or 0),
        'transporterId': str(transport.get('transporter_id') or '').strip().upper(),
        'transporterName': str(transport.get('transporter_name') or '').strip(),
        'transDocNo': str(transport.get('trans_doc_no') or '').strip(),
        'transMode': str(transport.get('trans_mode') or '1'),
        'transDistance': int(transport.get('distance_km') or 0),
        'transDocDate': str(transport.get('trans_doc_date') or doc_date.strftime('%d/%m/%Y')),
        'vehicleNo': str(transport.get('vehicle_no') or transport.get('vehicle_number') or '').strip().upper().replace(' ', ''),
        'vehicleType': str(transport.get('vehicle_type') or 'R'),
        'itemList': item_list,
    }


def save_eway_bill_draft(
    tenant,
    *,
    invoice_id: Optional[str] = None,
    challan_id: Optional[str] = None,
    transfer_id: Optional[str] = None,
    credit_note_id: Optional[str] = None,
    debit_note_id: Optional[str] = None,
    purchase_bill_id: Optional[str] = None,
    data: Optional[dict[str, Any]] = None,
    expected_version: Optional[int] = None,
) -> EWayBill:
    """Persist Draft Transport Details on a document before calling PeriOne/NIC."""
    data = data or {}
    doc_kind, doc_id, fk_kwargs = _resolve_doc_kwargs(
        invoice_id=invoice_id,
        challan_id=challan_id,
        transfer_id=transfer_id,
        credit_note_id=credit_note_id,
        debit_note_id=debit_note_id,
        purchase_bill_id=purchase_bill_id,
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
            ewb_doc_type = 'INV' if doc_kind in ('INV', 'PB') else 'CHL' if doc_kind in ('CHL', 'TRF') else 'OTH'
            ewb_supply_type = 'I' if doc_kind in ('CRN', 'PB') else 'O'
            default_sub = {'CHL': '4', 'TRF': '5', 'CRN': '6', 'DBN': '7'}.get(doc_kind, '1')
            return EWayBill.objects.create(
                doc_type=ewb_doc_type,
                supply_type=ewb_supply_type,
                sub_supply_type=str(data.get('sub_supply_type') or default_sub),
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
    credit_note_id: Optional[str] = None,
    debit_note_id: Optional[str] = None,
    purchase_bill_id: Optional[str] = None,
    transport: Optional[dict[str, Any]] = None,
    idempotency_key: str = '',
    request_id: str = '',
) -> tuple[EWayBill, bool]:
    """Two-Phase Claim -> Execute HTTP (outside DB TX) -> Finalize."""
    transport = transport or {}
    doc_kind, doc_id, fk_kwargs = _resolve_doc_kwargs(
        invoice_id=invoice_id,
        challan_id=challan_id,
        transfer_id=transfer_id,
        credit_note_id=credit_note_id,
        debit_note_id=debit_note_id,
        purchase_bill_id=purchase_bill_id,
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
    elif doc_kind in ('CRN', 'DBN', 'PB'):
        payload = _build_return_or_inward_ewb_payload(doc, doc_kind, tenant, transport, creds.gstin)
        ref_model = {'CRN': 'CreditNote', 'DBN': 'DebitNote', 'PB': 'PurchaseBill'}[doc_kind]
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
        from_state = int(data.get('from_state') or _state_code(getattr(tenant, 'gstin', '')[:2]) or 0)
        if not from_state:
            raise PeriOneAPIError('Supplier state code is required (set GSTIN or pass from_state).', status_code=422)
        payload = {
            'ewbNo': ewb.eway_bill_number,
            'vehicleNo': str(data.get('vehicle_no') or ewb.vehicle_number).strip().upper().replace(' ', ''),
            'fromPlace': str(data.get('from_place') or getattr(tenant, 'city', '') or '').strip(),
            'fromState': from_state,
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
        from_state = int(data.get('from_state') or _state_code(getattr(tenant, 'gstin', '')[:2]) or 0)
        if not from_state:
            raise PeriOneAPIError('Supplier state code is required (set GSTIN or pass from_state).', status_code=422)
        payload = {
            'ewbNo': ewb.eway_bill_number,
            'vehicleNo': str(data.get('vehicle_no') or ewb.vehicle_number).strip().upper().replace(' ', ''),
            'fromPlace': str(data.get('from_place') or getattr(tenant, 'city', '') or '').strip(),
            'fromStateCode': from_state,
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
        if ewb.generated_at and (timezone.now() - ewb.generated_at) > timedelta(hours=24):
            raise PeriOneAPIError(
                'e-Way Bill cannot be cancelled after 24 hours of generation (NIC rule).',
                status_code=422,
                errors=[{'code': 'CANCEL_WINDOW_EXPIRED', 'field': 'ewb_no', 'message': 'e-Way Bill cannot be cancelled after 24 hours of generation.'}],
            )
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
        if einvoice_obj and einvoice_obj.irn and (transport.get('vehicle_no') or transport.get('transporter_id')):
            # Prefer NIC's linked GENERATE_EWAYBILL by IRN to prevent duplicate/unlinked EWBs
            irn_ewb_payload = {
                'Irn': einvoice_obj.irn,
                'Distance': int(transport.get('distance_km') or 0),
                'TransMode': str(transport.get('trans_mode') or '1'),
                'TransId': str(transport.get('transporter_id') or '').strip().upper(),
                'TransName': str(transport.get('transporter_name') or '').strip(),
                'TransDocDt': str(transport.get('trans_doc_date') or invoice.invoice_date.strftime('%d/%m/%Y')),
                'TransDocNo': str(transport.get('trans_doc_no') or '').strip(),
                'VehNo': str(transport.get('vehicle_no') or transport.get('vehicle_number') or '').strip().upper().replace(' ', ''),
                'VehType': str(transport.get('vehicle_type') or 'R'),
            }
            res = gw.generate_eway_bill_by_irn(
                irn_ewb_payload,
                idempotency_key=f'{idempotency_key}:ewb_by_irn' if idempotency_key else '',
                reference_model='SalesInvoice',
                reference_id=invoice_id,
                consume_credit=True,
                config=cfg,
            )
            data = res.get('data') or res.get('Data') or res
            ewb_no = str(data.get('EwbNo') or data.get('ewayBillNo') or '')
            gen_dt = _parse_perione_dt(data.get('EwbDt')) or timezone.now()
            valid_dt = _parse_perione_dt(data.get('EwbValidTill')) or (gen_dt + timedelta(days=1))
            with transaction.atomic():
                ewb_obj = EWayBill.objects.create(
                    invoice=invoice,
                    eway_bill_number=ewb_no,
                    doc_type='INV',
                    supply_type='O',
                    sub_supply_type='1',
                    vehicle_number=irn_ewb_payload['VehNo'],
                    vehicle_type=irn_ewb_payload['VehType'],
                    trans_mode=irn_ewb_payload['TransMode'],
                    transporter_id=irn_ewb_payload['TransId'],
                    transporter_name=irn_ewb_payload['TransName'],
                    trans_doc_no=irn_ewb_payload['TransDocNo'],
                    trans_doc_date=irn_ewb_payload['TransDocDt'],
                    distance_km=irn_ewb_payload['Distance'],
                    from_pincode=str(transport.get('from_pincode') or getattr(tenant, 'pincode', '') or ''),
                    to_pincode=str(transport.get('to_pincode') or getattr(getattr(invoice, 'customer', None), 'pincode', '') or ''),
                    is_demo=(cfg.mode != 'live'),
                    idempotency_key=f'{idempotency_key}:ewb_by_irn' if idempotency_key else '',
                    generated_at=gen_dt,
                    valid_until=valid_dt,
                    status='generated',
                    raw_response=res,
                    version=1,
                    created_by=tenant,
                )
        else:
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
        if einv.ack_date and (timezone.now() - einv.ack_date) > timedelta(hours=24):
            raise PeriOneAPIError(
                'e-Invoice IRN cannot be cancelled after 24 hours of generation (NIC error 2270).',
                status_code=422,
                errors=[{'code': 'NIC_2270', 'field': 'irn', 'message': 'IRN cannot be cancelled after 24 hours of generation.'}],
            )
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
