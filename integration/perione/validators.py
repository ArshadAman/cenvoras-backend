"""Strict pre-flight validation for e-Way Bill & e-Invoice payloads (zero hardcoded fallbacks)."""
import re
from typing import Any

GSTIN_RE = re.compile(r'^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[0-9A-Z]{3}$')
PINCODE_RE = re.compile(r'^[1-9][0-9]{5}$')
VEHICLE_NO_RE = re.compile(r'^[A-Z]{2}[0-9]{1,2}[A-Z]{0,3}[0-9]{4}$')
HSN_RE = re.compile(r'^[0-9]{4,8}$')


class PreFlightValidationError(Exception):
    """Raised when document/transport data fails local NIC pre-flight validation."""

    def __init__(self, errors: list[dict[str, str]]):
        super().__init__(errors[0]['message'] if errors else 'Pre-flight validation failed.')
        self.errors = errors


def _add(errors: list[dict[str, str]], field: str, code: str, message: str) -> None:
    errors.append({'code': code, 'field': field, 'message': message})


def validate_eway_payload(payload: dict[str, Any]) -> None:
    errors: list[dict[str, str]] = []

    from_gstin = str(payload.get('fromGstin') or '').strip().upper()
    if not GSTIN_RE.match(from_gstin):
        _add(errors, 'from_gstin', 'INVALID_GSTIN', 'Supplier GSTIN must be a valid 15-character GSTIN.')

    to_gstin = str(payload.get('toGstin') or '').strip().upper()
    if to_gstin != 'URP' and not GSTIN_RE.match(to_gstin):
        _add(errors, 'to_gstin', 'INVALID_GSTIN', 'Recipient GSTIN must be a valid 15-character GSTIN or URP.')

    from_pin = str(payload.get('fromPincode') or '').strip()
    if not PINCODE_RE.match(from_pin):
        _add(errors, 'from_pincode', 'INVALID_PINCODE', 'Source pincode is required and must be a valid 6-digit Indian pincode.')

    to_pin = str(payload.get('toPincode') or '').strip()
    if not PINCODE_RE.match(to_pin):
        _add(errors, 'to_pincode', 'INVALID_PINCODE', 'Destination pincode is required and must be a valid 6-digit Indian pincode.')

    for fld in ('fromStateCode', 'toStateCode'):
        val = int(payload.get(fld) or 0)
        if not (1 <= val <= 38 or val == 97):
            _add(errors, fld, 'INVALID_STATE_CODE', f'{fld} must be a valid GST state code (01–38).')

    trans_mode = str(payload.get('transMode') or '1')
    if trans_mode not in ('1', '2', '3', '4'):
        _add(errors, 'trans_mode', 'INVALID_TRANS_MODE', 'Transport mode must be 1 (Road), 2 (Rail), 3 (Air), or 4 (Ship).')

    distance = int(payload.get('transDistance') or 0)
    if distance < 0 or distance > 4000:
        _add(errors, 'distance_km', 'INVALID_DISTANCE', 'Distance must be between 0 and 4000 km.')

    vehicle_no = str(payload.get('vehicleNo') or '').strip().upper()
    trans_id = str(payload.get('transporterId') or '').strip().upper()
    trans_doc_no = str(payload.get('transDocNo') or '').strip()
    if trans_mode == '1' and vehicle_no and not VEHICLE_NO_RE.match(vehicle_no.replace(' ', '').replace('-', '')):
        _add(errors, 'vehicle_no', 'INVALID_VEHICLE_NO', 'Vehicle number format is invalid (example: KA01AB1234).')
    if trans_mode == '1' and not vehicle_no and not trans_id:
        _add(errors, 'vehicle_no', 'MISSING_PART_B', 'Provide either Vehicle Number (Part-B) or Transporter ID for Road transport.')
    if trans_mode in ('2', '3', '4') and not trans_doc_no:
        _add(errors, 'trans_doc_no', 'MISSING_TRANS_DOC', 'Transporter document number is required for Rail, Air, or Ship transport.')

    items = payload.get('itemList') or []
    if not items:
        _add(errors, 'items', 'EMPTY_ITEMS', 'At least one line item is required.')
    for idx, item in enumerate(items, 1):
        hsn = str(item.get('hsnCode') or '').strip()
        if not HSN_RE.match(hsn):
            _add(errors, f'items[{idx - 1}].hsn_code', 'INVALID_HSN', f'Line item #{idx} requires a valid 4–8 digit HSN code.')

    if errors:
        raise PreFlightValidationError(errors)


def validate_einvoice_payload(payload: dict[str, Any]) -> None:
    errors: list[dict[str, str]] = []
    seller = payload.get('SellerDtls') or {}
    buyer = payload.get('BuyerDtls') or {}

    if not GSTIN_RE.match(str(seller.get('Gstin') or '').strip().upper()):
        _add(errors, 'from_gstin', 'INVALID_GSTIN', 'Seller GSTIN must be a valid 15-character GSTIN.')
    if not GSTIN_RE.match(str(buyer.get('Gstin') or '').strip().upper()):
        _add(errors, 'to_gstin', 'INVALID_GSTIN', 'Buyer GSTIN must be a valid 15-character GSTIN for B2B e-Invoice.')
    if not PINCODE_RE.match(str(seller.get('Pin') or '').strip()):
        _add(errors, 'from_pincode', 'INVALID_PINCODE', 'Seller pincode must be a valid 6-digit Indian pincode.')
    if not PINCODE_RE.match(str(buyer.get('Pin') or '').strip()):
        _add(errors, 'to_pincode', 'INVALID_PINCODE', 'Buyer pincode must be a valid 6-digit Indian pincode.')

    val_dtls = payload.get('ValDtls') or {}
    for req_key in ('AssVal', 'CgstVal', 'SgstVal', 'IgstVal', 'TotInvVal'):
        if req_key not in val_dtls:
            _add(errors, f'ValDtls.{req_key}', 'MISSING_VAL_DTLS', f'e-Invoice ValDtls.{req_key} is required by NIC IRP V1.03.')

    items = payload.get('ItemList') or []
    if not items:
        _add(errors, 'items', 'EMPTY_ITEMS', 'At least one line item is required.')
    for idx, item in enumerate(items, 1):
        hsn = str(item.get('HsnCd') or '').strip()
        if not HSN_RE.match(hsn):
            _add(errors, f'items[{idx - 1}].hsn_code', 'INVALID_HSN', f'Line item #{idx} requires a valid 4–8 digit HSN code.')
        if item.get('IsServc') not in ('Y', 'N'):
            _add(errors, f'items[{idx - 1}].is_servc', 'INVALID_IS_SERVC', f'Line item #{idx} requires IsServc ("Y" or "N").')
        for item_key in ('AssAmt', 'TotItemVal'):
            if item_key not in item:
                _add(errors, f'items[{idx - 1}].{item_key}', 'MISSING_ITEM_FIELD', f'Line item #{idx} is missing {item_key}.')

    if errors:
        raise PreFlightValidationError(errors)
