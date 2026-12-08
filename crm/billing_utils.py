from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from html import escape
from typing import Any

from billing.html_pdf_service import render_html_to_vector_pdf

TWO_PLACES = Decimal('0.01')


def _q2(val: Decimal) -> Decimal:
    return val.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def compute_line_item_totals(item: dict[str, Any]) -> dict[str, Decimal]:
    """Compute net taxable amount, tax_amount, and line_total for a service line item."""
    qty = Decimal(str(item.get('quantity', 1) or 1))
    unit_price = Decimal(str(item.get('unit_price', 0) or 0))
    discount_pct = Decimal(str(item.get('discount_percent', 0) or 0))
    gst_rate = Decimal(str(item.get('gst_rate', 18) or 0))

    gross = _q2(qty * unit_price)
    discount = _q2(gross * discount_pct / Decimal('100'))
    taxable = _q2(gross - discount)
    tax_amount = _q2(taxable * gst_rate / Decimal('100'))
    line_total = _q2(taxable + tax_amount)
    return {
        'gross': gross,
        'discount': discount,
        'taxable': taxable,
        'tax_amount': tax_amount,
        'line_total': line_total,
    }


def split_gst_components(
    tax_total: Decimal,
    tenant_state: str | None,
    place_of_supply: str | None,
) -> dict[str, Decimal]:
    """Split GST into CGST+SGST (intra-state) or IGST (inter-state)."""
    t_state = (tenant_state or '').strip().lower()
    pos = (place_of_supply or '').strip().lower()
    is_intra = not pos or not t_state or pos == t_state
    if is_intra:
        half = _q2(tax_total / Decimal('2'))
        return {'cgst': half, 'sgst': _q2(tax_total - half), 'igst': Decimal('0.00')}
    return {'cgst': Decimal('0.00'), 'sgst': Decimal('0.00'), 'igst': _q2(tax_total)}


def compute_document_totals(items: list[dict[str, Any]]) -> dict[str, Decimal]:
    """Aggregate subtotal (taxable), discount_amount, tax_total, and total_amount."""
    subtotal = Decimal('0.00')
    discount_amount = Decimal('0.00')
    tax_total = Decimal('0.00')
    total_amount = Decimal('0.00')

    for item in items:
        res = compute_line_item_totals(item)
        subtotal += res['taxable']
        discount_amount += res['discount']
        tax_total += res['tax_amount']
        total_amount += res['line_total']

    return {
        'subtotal': _q2(subtotal),
        'discount_amount': _q2(discount_amount),
        'tax_total': _q2(tax_total),
        'total_amount': _q2(total_amount),
    }


def next_crm_sequence(model_cls, tenant, field_name: str, prefix: str) -> str:
    """Generate sequential document numbers like QT-CRM-0001 or INV-CRM-0001."""
    count = model_cls.objects.filter(tenant=tenant).count() + 1
    candidate = f"{prefix}-{count:04d}"
    while model_cls.objects.filter(tenant=tenant, **{field_name: candidate}).exists():
        count += 1
        candidate = f"{prefix}-{count:04d}"
    return candidate


def render_agency_quote_html(quote) -> str:
    """Render a clean GST-ready HTML quotation matching Cenvora ERP PDF styling."""
    tenant = quote.tenant
    gst_split = split_gst_components(quote.tax_total, getattr(tenant, 'state', ''), quote.place_of_supply)
    rows_html = []
    for idx, item in enumerate(quote.items.all(), start=1):
        desc_html = f'<div class="sub">{escape(item.description)}</div>' if item.description else ''
        rows_html.append(
            f"<tr>"
            f"<td>{idx}</td>"
            f"<td><strong>{escape(item.name)}</strong>"
            f"{desc_html}</td>"
            f"<td>{escape(item.sac_code)}</td>"
            f"<td>{escape(item.get_billing_unit_display())}</td>"
            f"<td class='num'>{item.quantity}</td>"
            f"<td class='num'>{item.unit_price:,.2f}</td>"
            f"<td class='num'>{item.gst_rate}%</td>"
            f"<td class='num'>{item.line_total:,.2f}</td>"
            f"</tr>"
        )

    client_name = ''
    if quote.account_id:
        client_name = quote.account.name
    elif quote.contact_id:
        client_name = str(quote.contact)

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #111827; font-size: 12px; margin: 28px; }}
  .header {{ display: flex; justify-content: space-between; border-bottom: 2px solid #111827; padding-bottom: 14px; margin-bottom: 18px; }}
  .brand {{ font-size: 20px; font-weight: 800; }}
  .meta {{ text-align: right; font-size: 11px; color: #4B5563; }}
  .badge {{ display: inline-block; padding: 3px 8px; border-radius: 999px; background: #EEF2FF; color: #3730A3; font-weight: 700; font-size: 10px; text-transform: uppercase; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 16px; }}
  th {{ background: #F3F4F6; text-align: left; padding: 8px; font-size: 11px; border-bottom: 1px solid #D1D5DB; }}
  td {{ padding: 8px; border-bottom: 1px solid #E5E7EB; vertical-align: top; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .sub {{ font-size: 10px; color: #6B7280; margin-top: 2px; }}
  .totals {{ width: 280px; margin-left: auto; margin-top: 16px; }}
  .totals td {{ border: none; padding: 4px 8px; }}
  .grand {{ font-size: 14px; font-weight: 800; border-top: 2px solid #111827 !important; }}
  .terms {{ margin-top: 24px; padding-top: 12px; border-top: 1px solid #E5E7EB; font-size: 11px; color: #4B5563; }}
</style>
</head>
<body>
  <div class="header">
    <div>
      <div class="brand">{escape(getattr(tenant, 'business_name', None) or tenant.username)}</div>
      <div>{escape(getattr(tenant, 'business_address', '') or '')}</div>
      {f"<div>GSTIN: {escape(tenant.gstin)}</div>" if getattr(tenant, 'gstin', None) else ""}
    </div>
    <div class="meta">
      <div class="badge">Quotation / Proposal</div>
      <div style="font-size:15px;font-weight:700;color:#111827;margin-top:4px;">{escape(quote.quote_number)}</div>
      <div>Issue Date: {quote.issue_date}</div>
      {f"<div>Valid Until: {quote.valid_until}</div>" if quote.valid_until else ""}
    </div>
  </div>
  <div><strong>Prepared For:</strong> {escape(client_name or 'Client')}</div>
  <div style="margin-top:4px;"><strong>Subject:</strong> {escape(quote.title)}</div>
  <table>
    <thead>
      <tr>
        <th>#</th><th>Service / Scope</th><th>SAC</th><th>Unit</th><th class="num">Qty</th><th class="num">Rate ({escape(quote.currency)})</th><th class="num">GST</th><th class="num">Total</th>
      </tr>
    </thead>
    <tbody>
      {''.join(rows_html)}
    </tbody>
  </table>
  <table class="totals">
    <tr><td>Subtotal</td><td class="num">{quote.currency} {quote.subtotal:,.2f}</td></tr>
    {f"<tr><td>CGST</td><td class='num'>{quote.currency} {gst_split['cgst']:,.2f}</td></tr><tr><td>SGST</td><td class='num'>{quote.currency} {gst_split['sgst']:,.2f}</td></tr>" if gst_split['igst'] == 0 else f"<tr><td>IGST</td><td class='num'>{quote.currency} {gst_split['igst']:,.2f}</td></tr>"}
    <tr><td class="grand">Total</td><td class="num grand">{quote.currency} {quote.total_amount:,.2f}</td></tr>
  </table>
  {f"<div class='terms'><strong>Terms &amp; Conditions</strong><br/>{escape(quote.terms_and_conditions)}</div>" if quote.terms_and_conditions else ""}
</body>
</html>"""


def render_agency_quote_pdf(quote) -> bytes:
    """Render an AgencyQuote as a vector PDF using Cenvora's Chromium PDF service."""
    html = render_agency_quote_html(quote)
    return render_html_to_vector_pdf(html)


def render_agency_invoice_html(invoice) -> str:
    """Render a GST-ready service/milestone AgencyInvoice HTML document."""
    tenant = invoice.tenant
    gst_split = split_gst_components(invoice.tax_total, getattr(tenant, 'state', ''), invoice.place_of_supply)
    rows_html = []
    for idx, item in enumerate(invoice.items.all(), start=1):
        desc_html = f'<div class="sub">{escape(item.description)}</div>' if item.description else ''
        rows_html.append(
            f"<tr>"
            f"<td>{idx}</td>"
            f"<td><strong>{escape(item.name)}</strong>"
            f"{desc_html}</td>"
            f"<td>{escape(item.sac_code)}</td>"
            f"<td>{escape(item.get_billing_unit_display())}</td>"
            f"<td class='num'>{item.quantity}</td>"
            f"<td class='num'>{item.unit_price:,.2f}</td>"
            f"<td class='num'>{item.gst_rate}%</td>"
            f"<td class='num'>{item.line_total:,.2f}</td>"
            f"</tr>"
        )

    client_name = ''
    if invoice.account_id:
        client_name = invoice.account.name
    elif invoice.contact_id:
        client_name = str(invoice.contact)

    bank_parts = []
    if getattr(tenant, 'bank_name', None):
        bank_parts.append(f"Bank: {escape(tenant.bank_name)}")
    if getattr(tenant, 'bank_account_number', None):
        bank_parts.append(f"A/C: {escape(tenant.bank_account_number)}")
    if getattr(tenant, 'bank_ifsc_code', None):
        bank_parts.append(f"IFSC: {escape(tenant.bank_ifsc_code)}")
    if getattr(tenant, 'bank_upi_id', None):
        bank_parts.append(f"UPI: {escape(tenant.bank_upi_id)}")

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #111827; font-size: 12px; margin: 28px; }}
  .header {{ display: flex; justify-content: space-between; border-bottom: 2px solid #111827; padding-bottom: 14px; margin-bottom: 18px; }}
  .brand {{ font-size: 20px; font-weight: 800; }}
  .meta {{ text-align: right; font-size: 11px; color: #4B5563; }}
  .badge {{ display: inline-block; padding: 3px 8px; border-radius: 999px; background: #ECFDF5; color: #065F46; font-weight: 700; font-size: 10px; text-transform: uppercase; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 16px; }}
  th {{ background: #F3F4F6; text-align: left; padding: 8px; font-size: 11px; border-bottom: 1px solid #D1D5DB; }}
  td {{ padding: 8px; border-bottom: 1px solid #E5E7EB; vertical-align: top; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .sub {{ font-size: 10px; color: #6B7280; margin-top: 2px; }}
  .totals {{ width: 280px; margin-left: auto; margin-top: 16px; }}
  .totals td {{ border: none; padding: 4px 8px; }}
  .grand {{ font-size: 14px; font-weight: 800; border-top: 2px solid #111827 !important; }}
  .bank {{ margin-top: 24px; padding: 12px; background: #F9FAFB; border: 1px solid #E5E7EB; border-radius: 8px; font-size: 11px; color: #374151; }}
</style>
</head>
<body>
  <div class="header">
    <div>
      <div class="brand">{escape(getattr(tenant, 'business_name', None) or tenant.username)}</div>
      <div>{escape(getattr(tenant, 'business_address', '') or '')}</div>
      {f"<div>GSTIN: {escape(tenant.gstin)}</div>" if getattr(tenant, 'gstin', None) else ""}
    </div>
    <div class="meta">
      <div class="badge">Tax Invoice · {escape(invoice.get_invoice_type_display())}</div>
      <div style="font-size:15px;font-weight:700;color:#111827;margin-top:4px;">{escape(invoice.invoice_number)}</div>
      <div>Issue Date: {invoice.issue_date}</div>
      <div>Due Date: {invoice.due_date}</div>
    </div>
  </div>
  <div><strong>Billed To:</strong> {escape(client_name or 'Client')}</div>
  {f"<div style='margin-top:4px;'><strong>Milestone:</strong> {escape(invoice.milestone_label)}</div>" if invoice.milestone_label else ""}
  <table>
    <thead>
      <tr>
        <th>#</th><th>Service / Scope</th><th>SAC</th><th>Unit</th><th class="num">Qty</th><th class="num">Rate ({escape(invoice.currency)})</th><th class="num">GST</th><th class="num">Total</th>
      </tr>
    </thead>
    <tbody>
      {''.join(rows_html)}
    </tbody>
  </table>
  <table class="totals">
    <tr><td>Subtotal</td><td class="num">{invoice.currency} {invoice.subtotal:,.2f}</td></tr>
    {f"<tr><td>CGST</td><td class='num'>{invoice.currency} {gst_split['cgst']:,.2f}</td></tr><tr><td>SGST</td><td class='num'>{invoice.currency} {gst_split['sgst']:,.2f}</td></tr>" if gst_split['igst'] == 0 else f"<tr><td>IGST</td><td class='num'>{invoice.currency} {gst_split['igst']:,.2f}</td></tr>"}
    <tr><td class="grand">Total</td><td class="num grand">{invoice.currency} {invoice.total_amount:,.2f}</td></tr>
    <tr><td>Paid</td><td class="num">{invoice.currency} {invoice.amount_paid:,.2f}</td></tr>
    <tr><td><strong>Balance Due</strong></td><td class="num"><strong>{invoice.currency} {invoice.balance_due:,.2f}</strong></td></tr>
  </table>
  {f"<div class='bank'><strong>Payment Details</strong><br/>{' &nbsp;|&nbsp; '.join(bank_parts)}</div>" if bank_parts else ""}
</body>
</html>"""


def render_agency_invoice_pdf(invoice) -> bytes:
    """Render an AgencyInvoice as a vector PDF using Cenvora's Chromium PDF service."""
    html = render_agency_invoice_html(invoice)
    return render_html_to_vector_pdf(html)
