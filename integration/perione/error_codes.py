"""NIC / PeriOne error code mapper turning raw codes into field-level actionable errors."""
from typing import Any

# Curated map of the most common NIC E-Way Bill & e-Invoice error codes
NIC_ERROR_MAP: dict[str, tuple[str, str]] = {
    '100': ('auth', 'Invalid JSON payload sent to NIC/PeriOne.'),
    '101': ('auth', 'Invalid API username.'),
    '102': ('auth', 'Invalid API password.'),
    '103': ('auth', 'Invalid Client ID or Client Secret.'),
    '105': ('auth', 'Invalid or expired authentication token.'),
    '106': ('auth', 'API authentication failed for this GSTIN.'),
    '108': ('gstin', 'Invalid GSTIN format or GSTIN not registered for API access.'),
    '201': ('from_gstin', 'Invalid supplier GSTIN.'),
    '202': ('to_gstin', 'Invalid recipient GSTIN.'),
    '203': ('doc_no', 'Invalid document number format.'),
    '204': ('doc_date', 'Invalid document date (cannot be in the future).'),
    '215': ('items', 'Invalid HSN code on one or more line items.'),
    '217': ('items', 'HSN code does not exist in GST master.'),
    '221': ('totals', 'Total taxable value does not match sum of item taxable values.'),
    '222': ('totals', 'Invalid CGST/SGST/IGST tax computation.'),
    '224': ('to_pincode', 'Invalid destination pincode (must be a valid 6-digit Indian pincode).'),
    '225': ('from_pincode', 'Invalid source pincode (must be a valid 6-digit Indian pincode).'),
    '232': ('trans_mode', 'Invalid transport mode (use 1=Road, 2=Rail, 3=Air, 4=Ship).'),
    '238': ('auth_token', 'Invalid or expired NIC auth token. Please retry to refresh authentication.'),
    '306': ('vehicle_no', 'Vehicle number is required for Road transport when Part-B is filled.'),
    '307': ('trans_doc_no', 'Transporter document number is required for Rail/Air/Ship.'),
    '312': ('doc_no', 'An active e-Way Bill already exists for this document number.'),
    '329': ('ewb_no', 'e-Way Bill is already cancelled.'),
    '358': ('distance_km', 'Distance between pincodes exceeds NIC permitted limit.'),
    '2150': ('irn', 'Duplicate IRN — an e-Invoice already exists for this document.'),
    '2270': ('irn', 'IRN cannot be cancelled after 24 hours of generation.'),
    '4002': ('ewb_no', 'e-Way Bill already generated for this IRN.'),
}


def _lookup_cached_error_desc(code: str) -> str:
    """Enrich unknown NIC codes using the cached PeriOne geterrorlist response when available."""
    try:
        from django.core.cache import cache
        cached = cache.get('perione:eway:error_list')
        if not isinstance(cached, dict):
            return ''
        items = cached.get('data') or cached.get('errorCodes') or cached.get('errors') or []
        if isinstance(items, dict):
            return str(items.get(code) or '')
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, dict) and str(entry.get('errorCode') or entry.get('code') or '') == code:
                    return str(entry.get('errorDesc') or entry.get('message') or '')
    except Exception:
        pass
    return ''


def map_nic_errors(raw: Any, default_message: str = 'PeriOne/NIC request failed.') -> list[dict[str, str]]:
    """Normalize PeriOne/NIC error payloads into [{ code, field, message }]."""
    errors: list[dict[str, str]] = []
    if not isinstance(raw, dict):
        return [{'code': 'PERIONE_ERROR', 'field': '', 'message': default_message}]

    # Format A: e-Invoice ErrorDetails array
    err_details = raw.get('ErrorDetails') or (raw.get('error') or {}).get('ErrorDetails')
    if isinstance(err_details, list):
        for item in err_details:
            code = str(item.get('ErrorCode') or 'NIC_ERROR')
            field, friendly = NIC_ERROR_MAP.get(code, ('', str(item.get('ErrorMessage') or _lookup_cached_error_desc(code) or default_message)))
            errors.append({'code': f'NIC_{code}', 'field': field, 'message': friendly})

    # Format B: E-Way Bill errorCodes comma-separated string inside error.message or errorCodes
    if not errors:
        error_obj = raw.get('error')
        raw_codes = raw.get('errorCodes') or (error_obj.get('errorCodes') if isinstance(error_obj, dict) else '')
        if isinstance(raw_codes, str) and raw_codes.strip():
            for part in raw_codes.split(','):
                code = part.strip()
                if not code:
                    continue
                field, friendly = NIC_ERROR_MAP.get(code, ('', _lookup_cached_error_desc(code) or default_message))
                errors.append({'code': f'NIC_{code}', 'field': field, 'message': friendly})

    # Format C: plain message fallback
    if not errors:
        msg = (
            (raw.get('error') or {}).get('message')
            if isinstance(raw.get('error'), dict)
            else raw.get('message') or raw.get('status_desc') or default_message
        )
        errors.append({'code': 'PERIONE_ERROR', 'field': '', 'message': str(msg)})

    return errors
