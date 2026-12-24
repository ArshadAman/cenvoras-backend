import hashlib
import io
import json
import math
import re
from decimal import Decimal
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Table, TableStyle, Spacer, KeepTogether, HRFlowable
)

from cenvoras.cache_utils import CACHE_TTL_MEDIUM, cache_get_or_set, tenant_cache_key


def safe_hex_color(hex_str, default_hex):
    """Safely convert hex string to ReportLab Color with fallback."""
    if not hex_str or not isinstance(hex_str, str):
        return colors.HexColor(default_hex)
    cleaned = hex_str.strip()
    if not cleaned.startswith('#'):
        cleaned = f"#{cleaned}"
    if len(cleaned) not in [4, 7]:
        return colors.HexColor(default_hex)
    try:
        return colors.HexColor(cleaned)
    except Exception:
        return colors.HexColor(default_hex)


def number_to_words(number):
    """Convert amount to Indian numbering system words (Rupees & Paise, Lakhs, Crores)."""
    try:
        val = Decimal(str(number if number is not None else 0)).quantize(Decimal('0.01'))
    except Exception:
        return "Zero Rupees Only"

    if val == Decimal('0.00'):
        return "Zero Rupees Only"

    is_negative = val < 0
    val = abs(val)
    rupees = int(val)
    paise = int((val - Decimal(rupees)) * 100)

    units = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
             "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
             "Seventeen", "Eighteen", "Nineteen"]
    tens = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]

    def convert_upto_999(num):
        words = []
        if num >= 100:
            words.append(units[num // 100] + " Hundred")
            num %= 100
        if num >= 20:
            words.append(tens[num // 10])
            if num % 10:
                words.append(units[num % 10])
        elif num > 0:
            words.append(units[num])
        return " ".join(words)

    def convert_indian_number(n):
        if n == 0:
            return ""
        parts = []
        crore = n // 10000000
        if crore > 0:
            parts.append(convert_indian_number(crore) + " Crore")
            n %= 10000000
        lakh = n // 100000
        if lakh > 0:
            parts.append(convert_upto_999(lakh) + " Lakh")
            n %= 100000
        thousand = n // 1000
        if thousand > 0:
            parts.append(convert_upto_999(thousand) + " Thousand")
            n %= 1000
        if n > 0:
            parts.append(convert_upto_999(n))
        return " ".join(parts).strip()

    result_parts = []
    if is_negative:
        result_parts.append("Minus")

    if rupees > 0:
        rupees_str = convert_indian_number(rupees)
        result_parts.append(f"{rupees_str} {'Rupee' if rupees == 1 else 'Rupees'}")

    if paise > 0:
        paise_str = convert_upto_999(paise)
        paise_unit = 'Paisa' if paise == 1 else 'Paise'
        if rupees > 0:
            result_parts.append(f"and {paise_str} {paise_unit}")
        else:
            result_parts.append(f"{paise_str} {paise_unit}")

    result_parts.append("Only")
    return " ".join(result_parts).strip()


def sort_challan_string(val):
    """Sort multi-challan sequence string in natural ascending order."""
    if not val:
        return ""
    sep = ';' if ';' in val else (',' if ',' in val else None)
    if not sep:
        return val.strip()
    parts = [p.strip() for p in val.split(sep) if p.strip()]
    parts.sort(key=lambda s: [int(c) if c.isdigit() else c.lower() for c in re.split(r'(\d+)', s)])
    return f" {sep} ".join(parts)


import base64
from reportlab.pdfgen import canvas


class NumberedCanvas(canvas.Canvas):
    """Two-pass canvas to dynamically compute and render exact total page count ('Page X of Y')."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_page_number(num_pages)
            super().showPage()
        super().save()

    def draw_page_number(self, page_count):
        self.saveState()
        self.setFont("Helvetica", 8)
        self.setFillColor(colors.HexColor("#888888"))
        self.drawRightString(200 * mm, 6 * mm, f"Page {self._pageNumber} of {page_count}")
        self.restoreState()


def get_logo_flowable(template, max_width=45 * mm, max_height=20 * mm):
    """Safely extract and construct a ReportLab Image flowable from base64 logo data."""
    if not isinstance(template, dict):
        return None
    branding = template.get('branding') if isinstance(template.get('branding'), dict) else {}
    logo_data = branding.get('logo') or template.get('logo')
    if not logo_data or not isinstance(logo_data, str):
        return None
    try:
        if logo_data.startswith('data:image'):
            _, encoded = logo_data.split(',', 1)
            raw_bytes = base64.b64decode(encoded)
            img_io = io.BytesIO(raw_bytes)
            img = RLImage(img_io)
            img._restrictSize(max_width, max_height)
            return img
    except Exception:
        return None
    return None


def _build_pdf_cache_key(invoice_obj, tenant, document_type, template_data):
    """Build a versioned Redis cache key that auto-invalidates on invoice or template changes."""
    items_sig = []
    try:
        items_mgr = getattr(invoice_obj, 'items', None)
        if items_mgr is not None:
            for it in items_mgr.all():
                items_sig.append((
                    str(getattr(it, 'id', '')),
                    str(getattr(it, 'quantity', '')),
                    str(getattr(it, 'price', '')),
                    str(getattr(it, 'amount', '')),
                    str(getattr(it, 'tax', '')),
                ))
    except Exception:
        pass

    payload = {
        'doc_type': document_type,
        'id': str(getattr(invoice_obj, 'id', '')),
        'num': str(
            getattr(invoice_obj, 'invoice_number', None)
            or getattr(invoice_obj, 'order_number', None)
            or getattr(invoice_obj, 'quotation_number', None)
            or getattr(invoice_obj, 'challan_number', None)
            or ''
        ),
        'status': str(getattr(invoice_obj, 'status', '')),
        'total': str(getattr(invoice_obj, 'total_amount', '')),
        'round_off': str(getattr(invoice_obj, 'round_off', '')),
        'updated': str(getattr(invoice_obj, 'updated_at', None) or getattr(invoice_obj, 'created_at', '')),
        'items': items_sig,
        'template': template_data or {},
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode('utf-8')
    ).hexdigest()[:20]
    tenant_id = getattr(tenant, 'id', tenant)
    return tenant_cache_key('pdf', tenant_id, document_type, getattr(invoice_obj, 'id', 'doc'), digest)


def get_or_render_invoice_pdf(invoice_obj, tenant, document_type='invoice', template_data=None):
    """
    Return cached ReportLab PDF bytes from Redis when available, otherwise render and cache.
    """
    key = _build_pdf_cache_key(invoice_obj, tenant, document_type, template_data)
    return cache_get_or_set(
        key,
        CACHE_TTL_MEDIUM,
        lambda: generate_invoice_pdf(
            invoice_obj=invoice_obj,
            tenant=tenant,
            document_type=document_type,
            template_data=template_data,
        ),
    )


def generate_invoice_pdf(invoice_obj, tenant, document_type='invoice', template_data=None):
    """
    Generate a high-performance, theme-aware native vector PDF.
    - Preserves custom layout styles (classic, professional, legend, billship, service, genz)
    - Full color palette support (primary, secondary, accent, tableHeader, totalRow, etc.)
    - File size typically 15KB - 35KB (<50KB) with zero raster downsampling blur
    - Automatically paginates multi-item invoices without slicing table rows
    - Repeats table headers across subsequent pages
    - Renders dynamic vector page numbers ('Page X of Y')
    """
    buffer = io.BytesIO()

    # Template config extraction
    template = template_data or {}
    layout_type = str(template.get('layoutType') or template.get('layout', {}).get('layoutType', 'classic')).lower()
    template_colors = template.get('colors', {})

    # Resolve palette
    primary_color = safe_hex_color(template_colors.get('primary'), '#1a1a2e')
    secondary_color = safe_hex_color(template_colors.get('secondary'), '#16213e')
    accent_color = safe_hex_color(template_colors.get('accent'), '#0f3460')
    text_color = safe_hex_color(template_colors.get('text'), '#1e293b')
    light_text_color = safe_hex_color(template_colors.get('lightText'), '#64748b')
    table_header_bg = safe_hex_color(template_colors.get('tableHeader'), '#f8fafc')
    table_border_color = safe_hex_color(template_colors.get('tableBorder'), '#e2e8f0')
    total_row_bg = safe_hex_color(template_colors.get('totalRow'), '#1a1a2e')
    total_text_color = safe_hex_color(template_colors.get('totalText'), '#ffffff')

    # Layout-specific header color overrides
    if layout_type == 'professional':
        th_bg = primary_color
        th_text_color = colors.HexColor('#ffffff')
    elif layout_type == 'legend':
        th_bg = secondary_color
        th_text_color = colors.HexColor('#ffffff')
    else:
        th_bg = table_header_bg
        th_text_color = primary_color

    # Document Setup (A4: 210mm x 297mm)
    margin = 10 * mm
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
    )
    content_width = 190 * mm

    styles = getSampleStyleSheet()

    # Custom Typography Styles
    title_style = ParagraphStyle(
        'DocTitle',
        fontName='Helvetica-Bold',
        fontSize=18,
        leading=22,
        textColor=primary_color,
    )
    subtitle_style = ParagraphStyle(
        'DocSubtitle',
        fontName='Helvetica-Bold',
        fontSize=11,
        leading=15,
        textColor=secondary_color,
    )
    body_bold = ParagraphStyle(
        'BodyBold',
        fontName='Helvetica-Bold',
        fontSize=9,
        leading=12,
        textColor=text_color,
    )
    body_style = ParagraphStyle(
        'BodyStyle',
        fontName='Helvetica',
        fontSize=8.5,
        leading=12,
        textColor=text_color,
    )
    small_muted = ParagraphStyle(
        'SmallMuted',
        fontName='Helvetica',
        fontSize=7.5,
        leading=10,
        textColor=light_text_color,
    )
    th_style = ParagraphStyle(
        'TableHeader',
        fontName='Helvetica-Bold',
        fontSize=8,
        leading=10,
        textColor=th_text_color,
    )
    th_style_right = ParagraphStyle(
        'TableHeaderRight',
        fontName='Helvetica-Bold',
        fontSize=8,
        leading=10,
        alignment=2,
        textColor=th_text_color,
    )
    td_style = ParagraphStyle(
        'TableCell',
        fontName='Helvetica',
        fontSize=8,
        leading=10.5,
        textColor=text_color,
    )
    td_style_bold = ParagraphStyle(
        'TableCellBold',
        fontName='Helvetica-Bold',
        fontSize=8,
        leading=10.5,
        textColor=text_color,
    )
    td_style_right = ParagraphStyle(
        'TableCellRight',
        fontName='Helvetica',
        fontSize=8,
        leading=10.5,
        alignment=2,
        textColor=text_color,
    )

    story = []

    # 1. Header Section
    is_quotation = (document_type == 'quotation')
    is_challan = (document_type == 'delivery_challan')
    is_sales_order = (document_type in ('sales_order', 'proforma'))
    is_draft = str(getattr(invoice_obj, 'status', '')).lower() == 'draft' or str(getattr(invoice_obj, 'invoice_number', '')).startswith('DFT-')
    if is_challan:
        doc_heading = "DELIVERY CHALLAN"
        doc_no_label = "Challan No"
        doc_date_label = "Challan Date"
    elif is_quotation:
        doc_heading = "QUOTATION"
        doc_no_label = "Quotation #"
        doc_date_label = "Quotation Date"
    elif is_sales_order:
        doc_heading = "PROFORMA INVOICE"
        doc_no_label = "Proforma Invoice #"
        doc_date_label = "Proforma Invoice Date"
    elif is_draft:
        doc_heading = "DRAFT INVOICE"
        doc_no_label = "Draft No"
        doc_date_label = "Date"
    else:
        doc_heading = "TAX INVOICE"
        doc_no_label = "Invoice No"
        doc_date_label = "Date"

    raw_challan = getattr(invoice_obj, 'challan_number', '') or ''
    challan_display = sort_challan_string(raw_challan) if (raw_challan and not is_challan) else ''

    biz_name = getattr(tenant, 'business_name', '') or getattr(tenant, 'username', '') or 'Business'
    biz_addr = getattr(tenant, 'business_address', '') or ''
    biz_gst = getattr(tenant, 'gstin', '') or ''
    biz_phone = getattr(tenant, 'phone', '') or ''
    biz_email = getattr(tenant, 'email', '') or ''

    inv_num = (
        getattr(invoice_obj, 'invoice_number', None)
        or getattr(invoice_obj, 'order_number', None)
        or getattr(invoice_obj, 'challan_number', None)
        or getattr(invoice_obj, 'quotation_number', None)
        or 'DRAFT'
    )

    inv_date = str(getattr(invoice_obj, 'invoice_date', None) or getattr(invoice_obj, 'quotation_date', None) or getattr(invoice_obj, 'date', ''))
    due_date = str(getattr(invoice_obj, 'due_date', '') or '')
    from billing.gst_utils import pos_display
    pos = pos_display(getattr(invoice_obj, 'place_of_supply', '') or '')
    vehicle_no = getattr(invoice_obj, 'vehicle_number', '') or ''
    status_text = (getattr(invoice_obj, 'status', '') or '').upper()

    logo_img = get_logo_flowable(template)

    so_ref = ""
    if hasattr(invoice_obj, 'sales_order') and invoice_obj.sales_order:
        so_ref = getattr(invoice_obj.sales_order, 'order_number', '') or str(invoice_obj.sales_order_id or '')
    elif getattr(invoice_obj, 'sales_order_number', None):
        so_ref = str(invoice_obj.sales_order_number)

    po_number = getattr(invoice_obj, 'po_number', '') or ''
    po_date = getattr(invoice_obj, 'po_date', None)
    sections = template.get('sections', {}) if isinstance(template, dict) else {}
    show_po = sections.get('showPONumber', True)
    po_date_str = ''
    if po_date:
        po_date_str = po_date.strftime('%d/%m/%Y') if hasattr(po_date, 'strftime') else str(po_date)

    if layout_type == 'professional':
        # Professional Full-Width Banner
        banner_left = f"<b><font size=14 color='#ffffff'>{biz_name}</font></b><br/>"
        if biz_addr:
            banner_left += f"<font color='#f1f5f9'>{biz_addr}</font><br/>"
        if biz_gst:
            banner_left += f"<b><font color='#ffffff'>GSTIN:</font></b> <font color='#f1f5f9'>{biz_gst}</font><br/>"
        if biz_phone or biz_email:
            contacts = [c for c in [f"Ph: {biz_phone}" if biz_phone else "", f"Email: {biz_email}" if biz_email else ""] if c]
            banner_left += f"<font color='#f1f5f9'>{' | '.join(contacts)}</font><br/>"

        banner_right = (
            f"<font size=14 color='#ffffff'><b>{doc_heading}</b></font><br/>"
            f"<font color='#ffffff'><b>{doc_no_label}:</b> {inv_num}</font><br/>"
            f"<font color='#f1f5f9'><b>{doc_date_label}:</b> {inv_date}</font><br/>"
        )
        if show_po and (po_number or so_ref):
            banner_right += f"<font color='#f1f5f9'><b>PO / Order:</b> {po_number or so_ref}</font><br/>"
        if show_po and po_date_str:
            banner_right += f"<font color='#f1f5f9'><b>PO Date:</b> {po_date_str}</font><br/>"
        if due_date:
            banner_right += f"<font color='#f1f5f9'><b>Due Date:</b> {due_date}</font><br/>"
        if pos:
            banner_right += f"<font color='#f1f5f9'><b>Place of Supply:</b> {pos}</font><br/>"
        if challan_display:
            banner_right += f"<font color='#f1f5f9'><b>Challan No:</b> {challan_display}</font><br/>"

        banner_table_data = [[
            Paragraph(banner_left, body_style),
            Paragraph(banner_right, body_style)
        ]]
        banner_table = Table(banner_table_data, colWidths=[120 * mm, 70 * mm])
        banner_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), primary_color),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('PADDING', (0, 0), (-1, -1), 3.5 * mm),
        ]))
        story.append(banner_table)
        story.append(Spacer(1, 4 * mm))

    elif layout_type == 'legend':
        # Legend Top Accent Bar
        story.append(HRFlowable(width="100%", thickness=3, color=accent_color, spaceAfter=3 * mm))
        company_info_text = f"<b><font size=14 color='{primary_color.hexval()}'>{biz_name}</font></b><br/>"
        if biz_addr:
            company_info_text += f"{biz_addr}<br/>"
        if biz_gst:
            company_info_text += f"<b>GSTIN:</b> {biz_gst}<br/>"
        if biz_phone or biz_email:
            contacts = [c for c in [f"Ph: {biz_phone}" if biz_phone else "", f"Email: {biz_email}" if biz_email else ""] if c]
            company_info_text += f"{' | '.join(contacts)}<br/>"

        invoice_meta_text = (
            f"<font size=13 color='{secondary_color.hexval()}'><b>{doc_heading}</b></font><br/>"
            f"<b>{doc_no_label}:</b> {inv_num}<br/>"
            f"<b>{doc_date_label}:</b> {inv_date}<br/>"
        )
        if show_po and (po_number or so_ref):
            invoice_meta_text += f"<b>PO / Order:</b> {po_number or so_ref}<br/>"
        if show_po and po_date_str:
            invoice_meta_text += f"<b>PO Date:</b> {po_date_str}<br/>"
        if due_date:
            invoice_meta_text += f"<b>Due Date:</b> {due_date}<br/>"
        if pos:
            invoice_meta_text += f"<b>Place of Supply:</b> {pos}<br/>"
        if challan_display:
            invoice_meta_text += f"<b>Challan No:</b> {challan_display}<br/>"

        col_left = [logo_img, Paragraph(company_info_text, body_style)] if logo_img else Paragraph(company_info_text, body_style)
        header_table = Table([[col_left, Paragraph(invoice_meta_text, body_style)]], colWidths=[115 * mm, 75 * mm])
        header_table.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('PADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4 * mm),
        ]))
        story.append(header_table)
        story.append(HRFlowable(width="100%", thickness=1, color=table_border_color, spaceAfter=4 * mm))

    else:
        # Classic, BillShip, Service, GenZ layouts
        company_info_text = f"<b><font size=14 color='{primary_color.hexval()}'>{biz_name}</font></b><br/>"
        if biz_addr:
            company_info_text += f"{biz_addr}<br/>"
        if biz_gst:
            company_info_text += f"<b>GSTIN:</b> {biz_gst}<br/>"
        if biz_phone or biz_email:
            contacts = [c for c in [f"Ph: {biz_phone}" if biz_phone else "", f"Email: {biz_email}" if biz_email else ""] if c]
            company_info_text += f"{' | '.join(contacts)}<br/>"

        so_ref = ""
        if hasattr(invoice_obj, 'sales_order') and invoice_obj.sales_order:
            so_ref = getattr(invoice_obj.sales_order, 'order_number', '') or str(invoice_obj.sales_order_id or '')

        invoice_meta_text = (
            f"<font size=13 color='{primary_color.hexval()}'><b>{doc_heading}</b></font><br/>"
            f"<b>{doc_no_label}:</b> {inv_num}<br/>"
            f"<b>{doc_date_label}:</b> {inv_date}<br/>"
        )
        if vehicle_no:
            invoice_meta_text += f"<b>Vehicle No:</b> {vehicle_no}<br/>"
        if show_po and (po_number or so_ref):
            invoice_meta_text += f"<b>PO / Order:</b> {po_number or so_ref}<br/>"
        if show_po and po_date_str:
            invoice_meta_text += f"<b>PO Date:</b> {po_date_str}<br/>"
        if due_date:
            invoice_meta_text += f"<b>Due Date:</b> {due_date}<br/>"
        if pos:
            invoice_meta_text += f"<b>Place of Supply:</b> {pos}<br/>"
        if challan_display:
            invoice_meta_text += f"<b>Challan No:</b> {challan_display}<br/>"

        col_left = [logo_img, Paragraph(company_info_text, body_style)] if logo_img else Paragraph(company_info_text, body_style)
        header_table = Table([[col_left, Paragraph(invoice_meta_text, body_style)]], colWidths=[115 * mm, 75 * mm])
        header_table.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('PADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 5 * mm),
        ]))
        story.append(header_table)
        story.append(HRFlowable(width="100%", thickness=1.5, color=primary_color, spaceAfter=4 * mm))

    # 2. Bill To / Ship To Section
    cust_name = getattr(invoice_obj, 'customer_name', '') or ''
    if not cust_name and getattr(invoice_obj, 'customer', None):
        cust_name = invoice_obj.customer.name

    bill_address = getattr(invoice_obj, 'customer_address', '') or ''
    if not bill_address and getattr(invoice_obj, 'customer', None):
        bill_address = invoice_obj.customer.address or ''

    ship_address = getattr(invoice_obj, 'delivery_address', '') or bill_address

    cust_gst = ''
    if getattr(invoice_obj, 'customer', None) and getattr(invoice_obj.customer, 'gstin', None):
        cust_gst = invoice_obj.customer.gstin

    addr_label = "CUSTOMER ADDRESS:" if is_challan else "BILL TO:"
    bill_to_text = (
        f"<b><font color='{secondary_color.hexval()}'>{addr_label}</font></b><br/>"
        f"<b>{cust_name}</b><br/>"
        f"{bill_address}<br/>"
    )
    if cust_gst:
        bill_to_text += f"<b>GSTIN:</b> {cust_gst}<br/>"

    ship_to_text = (
        f"<b><font color='{secondary_color.hexval()}'>SHIP TO:</font></b><br/>"
        f"<b>{cust_name}</b><br/>"
        f"{ship_address}<br/>"
    )
    # Rule 46: delivery address where it differs from the place of supply.
    _del = (getattr(invoice_obj, 'delivery_address', '') or '').strip()
    _pos_state = pos.split(' (')[0].strip().lower() if pos else ''
    if _del and _pos_state and _pos_state not in _del.lower():
        ship_to_text += f"<i>Delivery address differs from place of supply ({pos})</i><br/>"

    client_info_table = Table(
        [[Paragraph(bill_to_text, body_style), Paragraph(ship_to_text, body_style)]],
        colWidths=[95 * mm, 95 * mm]
    )
    client_info_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('PADDING', (0, 0), (-1, -1), 2.5 * mm),
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#fafafa')),
        ('BOX', (0, 0), (-1, -1), 0.5, table_border_color),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, table_border_color),
    ]))
    story.append(client_info_table)
    story.append(Spacer(1, 5 * mm))

    # 3. Line Items Table (with repeatRows=1 to never slice headers across pages)
    table_headers = [
        Paragraph("#", th_style),
        Paragraph("Item & Description", th_style),
        Paragraph("HSN/SAC", th_style),
        Paragraph("Qty", th_style_right),
        Paragraph("Rate (Rs.)", th_style_right),
        Paragraph("Disc (Rs.)", th_style_right),
        Paragraph("Tax (%)", th_style_right),
        Paragraph("Amount (Rs.)", th_style_right),
    ]
    items_data = [table_headers]

    raw_items = list(invoice_obj.items.all().select_related('product')) if hasattr(invoice_obj, 'items') else []
    
    subtotal = Decimal('0.00')
    total_tax = Decimal('0.00')

    for idx, item in enumerate(raw_items, start=1):
        if getattr(item, 'row_type', 'item') == 'note':
            item_desc = getattr(item, 'description', '') or ''
            from xml.sax.saxutils import escape
            clean_desc = escape(str(item_desc).strip()).replace('\n', '<br/>')
            row = [
                Paragraph("", td_style),
                Paragraph(f"<font color='#334155' size=7.5><b>Note:</b> {clean_desc}</font>", td_style),
                Paragraph("", td_style),
                Paragraph("", td_style),
                Paragraph("", td_style),
                Paragraph("", td_style),
                Paragraph("", td_style),
                Paragraph("", td_style),
            ]
            items_data.append(row)
            continue

        p_name = getattr(item.product, 'name', '') or getattr(item, 'description', '') or 'Item'
        hsn = getattr(item, 'hsn_sac_code', '') or (getattr(item.product, 'hsn_sac_code', '') if item.product else '') or '—'
        qty = Decimal(str(getattr(item, 'quantity', 0) or 0))
        free_qty = Decimal(str(getattr(item, 'free_quantity', 0) or 0))
        price = Decimal(str(getattr(item, 'price', 0) or 0))
        discount = Decimal(str(getattr(item, 'discount', 0) or 0))
        tax_pct = Decimal(str(getattr(item, 'tax', 0) or 0))

        from billing.sync_service import DocumentSyncService
        line_taxable = DocumentSyncService.calculate_line_amount(qty, price, discount)
        line_tax = DocumentSyncService.calculate_line_tax(qty, price, discount, tax_pct)
        line_amount = Decimal(str(getattr(item, 'amount', None) or (line_taxable + line_tax)))

        subtotal += line_taxable
        total_tax += line_tax

        # Item title + scheme badge if any
        desc_text = f"<b>{p_name}</b>"
        if free_qty > 0:
            desc_text += f"<br/><font color='#16a34a' size=7.5><b>+ {int(free_qty) if free_qty % 1 == 0 else Decimal(str(free_qty)).normalize()} Free (Promotional Offer)</b></font>"

        item_desc = getattr(item, 'description', '') or ''
        if not item_desc and hasattr(item, 'product') and item.product and getattr(item.product, 'description', ''):
            item_desc = item.product.description
        if item_desc and p_name != item_desc:
            from xml.sax.saxutils import escape
            clean_desc = escape(str(item_desc).strip()).replace('\n', '<br/>')
            desc_text += f"<br/><font color='#64748b' size=7>{clean_desc}</font>"

        # Manufacturer
        mfr = getattr(item, 'manufacturer', '') or (getattr(item.product, 'manufacturer', '') if getattr(item, 'product', None) else '')
        if mfr:
            from xml.sax.saxutils import escape
            clean_mfr = escape(str(mfr).strip())
            desc_text += f"<br/><font color='#64748b' size=7><i>Mfr: {clean_mfr}</i></font>"

        qty_display = f"{int(qty) if qty % 1 == 0 else Decimal(str(qty)).normalize()}"
        if getattr(item, 'unit', None):
            qty_display += f" {item.unit}"

        row = [
            Paragraph(str(idx), td_style),
            Paragraph(desc_text, td_style),
            Paragraph(str(hsn), td_style),
            Paragraph(qty_display, td_style_right),
            Paragraph(f"{price:,.2f}", td_style_right),
            Paragraph(f"{discount:,.2f}" if discount > 0 else "—", td_style_right),
            Paragraph(f"{tax_pct:.1f}%", td_style_right),
            Paragraph(f"{line_amount:,.2f}", td_style_bold),
        ]
        items_data.append(row)

    # Column widths totaling exactly 190mm
    col_widths = [8 * mm, 62 * mm, 20 * mm, 18 * mm, 24 * mm, 18 * mm, 16 * mm, 24 * mm]

    table_style_commands = [
        ('REPEATROWS', (0, 0), (-1, 0)),  # Table header repeats on subsequent pages
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND', (0, 0), (-1, 0), th_bg),
        ('TEXTCOLOR', (0, 0), (-1, 0), th_text_color),
        ('GRID', (0, 0), (-1, -1), 0.5, table_border_color),
        ('TOPPADDING', (0, 0), (-1, -1), 2.5 * mm),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5 * mm),
        ('LEFTPADDING', (0, 0), (-1, -1), 2 * mm),
        ('RIGHTPADDING', (0, 0), (-1, -1), 2 * mm),
    ]

    # Alternate row striping for enhanced visual polish
    for r_idx in range(1, len(items_data)):
        if r_idx % 2 == 0:
            table_style_commands.append(('BACKGROUND', (0, r_idx), (-1, r_idx), colors.HexColor('#fcfcfc')))

    items_table = Table(items_data, colWidths=col_widths, repeatRows=1)
    items_table.setStyle(TableStyle(table_style_commands))
    story.append(items_table)
    story.append(Spacer(1, 4 * mm))

    # 4. Summary and Tax Block (Kept together to avoid splitting)
    # Process additional charges (Freight, Packaging, Loading, etc.)
    charges = getattr(invoice_obj, 'additional_charges', []) or []
    from billing.sync_service import DocumentSyncService
    sanitized_charges, chg_taxable, chg_tax, _ = DocumentSyncService.process_additional_charges(charges)
    subtotal += chg_taxable
    total_tax += chg_tax

    subtotal = subtotal.quantize(Decimal('0.01'))
    total_tax = total_tax.quantize(Decimal('0.01'))
    unrounded_total = (subtotal + total_tax).quantize(Decimal('0.01'))
    round_off = Decimal(str(getattr(invoice_obj, 'round_off', 0) or 0)).quantize(Decimal('0.01'))
    if round_off != 0:
        from billing.round_off import compute_round_off
        base_amount = unrounded_total if len(items_data) > 1 else Decimal(str(getattr(invoice_obj, 'total_amount', 0) or 0))
        grand_total, computed_ro = compute_round_off(base_amount, apply=True)
        if len(items_data) > 1:
            round_off = computed_ro
    else:
        raw_total = getattr(invoice_obj, 'total_amount', None)
        grand_total = Decimal(str(raw_total)).quantize(Decimal('0.01')) if raw_total is not None else unrounded_total

    # Determine Intra-state vs Inter-state (CA Audit: state extracted from seller GSTIN)
    from billing.gst_utils import get_seller_state_code, get_pos_state_code
    seller_state_code = get_seller_state_code(tenant)
    customer_state = getattr(invoice_obj, 'place_of_supply', None) or (invoice_obj.customer.state if getattr(invoice_obj, 'customer', None) else None)
    pos_code = get_pos_state_code(customer_state, fallback_state=seller_state_code)
    is_interstate = (seller_state_code != pos_code)

    summary_rows = [
        [Paragraph("Items Subtotal:", body_style), Paragraph(f"Rs. {(subtotal - chg_taxable):,.2f}", td_style_right)],
    ]
    for chg in sanitized_charges:
        c_lbl = chg['name']
        if chg['tax_rate'] > 0:
            c_lbl += f" ({chg['tax_rate']:g}% GST)"
        summary_rows.append([Paragraph(f"{c_lbl}:", body_style), Paragraph(f"Rs. {Decimal(str(chg['amount'])):,.2f}", td_style_right)])
    if total_tax > 0:
        if is_interstate:
            summary_rows.append([Paragraph("Output IGST:", body_style), Paragraph(f"Rs. {total_tax:,.2f}", td_style_right)])
        else:
            total_tax_paise = int((total_tax * Decimal('100')).to_integral_value())
            cgst_amt = Decimal(total_tax_paise // 2) / Decimal('100')
            sgst_amt = (total_tax - cgst_amt).quantize(Decimal('0.01'))
            summary_rows.append([Paragraph("Output CGST:", body_style), Paragraph(f"Rs. {cgst_amt:,.2f}", td_style_right)])
            summary_rows.append([Paragraph("Output SGST:", body_style), Paragraph(f"Rs. {sgst_amt:,.2f}", td_style_right)])

    if round_off != 0:
        sign = '+' if round_off > 0 else '-'
        summary_rows.append([Paragraph("Round Off:", body_style), Paragraph(f"{sign}Rs. {abs(round_off):,.2f}", td_style_right)])

    summary_rows.append([
        Paragraph(f"<b><font size=10 color='{total_text_color.hexval()}'>TOTAL AMOUNT:</font></b>", body_bold),
        Paragraph(f"<b><font size=10 color='{total_text_color.hexval()}'>Rs. {grand_total:,.2f}</font></b>", td_style_right)
    ])

    summary_table = Table(summary_rows, colWidths=[45 * mm, 45 * mm])
    summary_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('PADDING', (0, 0), (-1, -1), 2 * mm),
        ('LINEBELOW', (0, 0), (-1, -2), 0.5, colors.HexColor('#eeeeee')),
        ('BACKGROUND', (0, -1), (-1, -1), total_row_bg),
    ]))

    # Amount in Words & Bank Info on Left Side
    amount_words = number_to_words(grand_total)
    left_notes = f"<b>Amount in Words:</b><br/><i>{amount_words}</i><br/><br/>"

    # Fetch InvoiceSettings for bank details / terms if available
    inv_settings = getattr(tenant, 'invoice_settings', None)
    terms_text = inv_settings.terms_conditions if inv_settings and inv_settings.terms_conditions else "1. Goods once sold will not be taken back.<br/>2. Payment is due upon receipt."
    left_notes += f"<b>Terms & Conditions:</b><br/>{terms_text}"

    totals_composite_table = Table(
        [[Paragraph(left_notes, small_muted), summary_table]],
        colWidths=[100 * mm, 90 * mm]
    )
    totals_composite_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('PADDING', (0, 0), (-1, -1), 1 * mm),
    ]))

    # Keep footer and summary block together
    footer_block = []
    footer_block.append(totals_composite_table)
    footer_block.append(Spacer(1, 4 * mm))

    # Statutory CGST Rule 48(4) e-Invoice (IRN / Ack / Signed QR) & e-Way Bill block
    if document_type == 'invoice' and hasattr(invoice_obj, 'e_invoices'):
        try:
            active_einv = invoice_obj.e_invoices.filter(status='generated').order_by('-created_at').first()
            active_ewb = (
                invoice_obj.eway_bills.filter(status='generated').order_by('-created_at').first()
                if hasattr(invoice_obj, 'eway_bills') else None
            )
            if active_einv or active_ewb:
                from reportlab.graphics.barcode.qr import QrCodeWidget
                from reportlab.graphics.shapes import Drawing

                lines = []
                if active_einv:
                    demo_tag = ' <font color="#b45309"><b>[SANDBOX]</b></font>' if active_einv.is_demo else ''
                    lines.append(f'<b>e-Invoice Details{demo_tag}</b>')
                    if active_einv.irn:
                        lines.append(f'<b>IRN:</b> {active_einv.irn}')
                    ack_dt = active_einv.ack_date.strftime('%d/%m/%Y %H:%M:%S') if active_einv.ack_date else '—'
                    lines.append(f'<b>Ack No:</b> {active_einv.ack_number or "—"} &nbsp;&nbsp; <b>Ack Date:</b> {ack_dt}')
                if active_ewb:
                    valid_str = active_ewb.valid_until.strftime('%d/%m/%Y %H:%M') if active_ewb.valid_until else '—'
                    lines.append(
                        f'<b>e-Way Bill No:</b> {active_ewb.eway_bill_number or "—"} '
                        f'&nbsp;&nbsp; <b>Vehicle:</b> {active_ewb.vehicle_number or "Part-A"} '
                        f'&nbsp;&nbsp; <b>Valid Until:</b> {valid_str}'
                    )

                qr_cell = ''
                if active_einv and active_einv.qr_code_data:
                    qr_widget = QrCodeWidget(active_einv.qr_code_data)
                    bounds = qr_widget.getBounds()
                    qw = bounds[2] - bounds[0]
                    qh = bounds[3] - bounds[1]
                    size = 24 * mm
                    d = Drawing(size, size, transform=[size / qw, 0, 0, size / qh, 0, 0])
                    d.add(qr_widget)
                    qr_cell = d

                stat_table = Table(
                    [[Paragraph('<br/>'.join(lines), small_muted), qr_cell]],
                    colWidths=[160 * mm, 30 * mm],
                )
                stat_table.setStyle(TableStyle([
                    ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                    ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
                    ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#cbd5e1')),
                    ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f8fafc')),
                    ('LEFTPADDING', (0, 0), (-1, -1), 3 * mm),
                    ('RIGHTPADDING', (0, 0), (-1, -1), 3 * mm),
                    ('TOPPADDING', (0, 0), (-1, -1), 2 * mm),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 2 * mm),
                ]))
                footer_block.append(stat_table)
                footer_block.append(Spacer(1, 4 * mm))
        except Exception:
            pass

    footer_block.append(Spacer(1, 2 * mm))

    # Signatory Block
    sig_text = (
        f"For <b>{biz_name}</b><br/><br/><br/><br/>"
        "<b>Authorized Signatory</b>"
    )
    sig_table = Table(
        [[Paragraph("<font color='#888'>This is a computer generated invoice.</font>", small_muted),
          Paragraph(sig_text, ParagraphStyle('Sig', parent=body_style, alignment=2))]],
        colWidths=[120 * mm, 70 * mm]
    )
    sig_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
        ('PADDING', (0, 0), (-1, -1), 0),
    ]))
    footer_block.append(sig_table)

    story.append(KeepTogether(footer_block))

    # Build PDF with dynamic NumberedCanvas for 'Page X of Y'
    doc.build(story, canvasmaker=NumberedCanvas)
    buffer.seek(0)
    return buffer.getvalue()
