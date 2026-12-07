import io
import json
import re

import openpyxl
import pandas as pd
from django.db import transaction

from lead_ops.models import Lead
from lead_ops.services.activity_log import log_group_activity


STANDARD_FIELD_ALIASES = {
    'name': {'name', 'full_name', 'full name', 'lead_name', 'lead name', 'contact', 'contact_name', 'customer', 'customer_name'},
    'phone': {'phone', 'phone_number', 'phone number', 'mobile', 'mobile_number', 'contact_number', 'tel', 'telephone'},
    'email': {'email', 'email_address', 'email address', 'e-mail', 'mail'},
    'company': {'company', 'company_name', 'company name', 'organization', 'org', 'business', 'business_name'},
    'source': {'source', 'lead_source', 'lead source', 'channel', 'origin'},
    'notes': {'notes', 'note', 'remarks', 'comment', 'comments', 'call_notes'},
}

EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


def _normalize_phone(phone):
    if not phone:
        return ''
    digits = re.sub(r'\D+', '', str(phone))
    return digits or str(phone).strip().lower()


def _clean_cell(val):
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ''
    if pd.isna(val):
        return ''
    return str(val).strip()


def generate_import_template_bytes():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Leads Template'
    headers = ['Name', 'Phone', 'Email', 'Company', 'Source', 'Notes']
    ws.append(headers)
    ws.append(['Aarav Sharma', '+919876543210', 'aarav@acme.in', 'Acme Corp', 'Website', 'Interested in demo'])
    ws.append(['Priya Nair', '+919811122233', 'priya@zenith.io', 'Zenith Tech', 'Referral', 'Follow up Tuesday'])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue()


def parse_tabular_file(uploaded_file):
    filename = (getattr(uploaded_file, 'name', '') or '').lower()
    uploaded_file.seek(0)
    if filename.endswith('.csv'):
        df = pd.read_csv(uploaded_file, dtype=str, keep_default_na=False)
    elif filename.endswith('.xlsx'):
        df = pd.read_excel(uploaded_file, dtype=str, keep_default_na=False, engine='openpyxl')
    elif filename.endswith('.xls'):
        df = pd.read_excel(uploaded_file, dtype=str, keep_default_na=False)
    else:
        raise ValueError('Unsupported file format. Please upload a .csv, .xlsx, or .xls file.')

    df.columns = [str(col).strip() for col in df.columns]
    rows = []
    for record in df.to_dict(orient='records'):
        cleaned = {col: _clean_cell(val) for col, val in record.items()}
        if any(cleaned.values()):
            rows.append(cleaned)
    return list(df.columns), rows


def auto_map_columns(columns):
    mapping = {}
    used_cols = set()
    lower_to_col = {col.strip().lower(): col for col in columns}

    for target_field, aliases in STANDARD_FIELD_ALIASES.items():
        for alias in aliases:
            if alias in lower_to_col and lower_to_col[alias] not in used_cols:
                mapping[target_field] = lower_to_col[alias]
                used_cols.add(lower_to_col[alias])
                break

    unmapped = [col for col in columns if col not in used_cols]
    return mapping, unmapped


def preview_import(uploaded_file):
    columns, rows = parse_tabular_file(uploaded_file)
    mapping, unmapped = auto_map_columns(columns)
    return {
        'columns': columns,
        'mapping': mapping,
        'unmapped_columns': unmapped,
        'total_rows': len(rows),
        'sample_rows': rows[:5],
    }


def commit_import(campaign, uploaded_file, mapping, actor):
    if isinstance(mapping, str):
        mapping = json.loads(mapping) if mapping.strip() else {}
    columns, rows = parse_tabular_file(uploaded_file)
    if not mapping:
        mapping, _ = auto_map_columns(columns)

    existing_phones = set()
    existing_emails = set()
    for existing in Lead.objects.filter(campaign=campaign).only('phone', 'email'):
        if existing.phone:
            existing_phones.add(_normalize_phone(existing.phone))
        if existing.email:
            existing_emails.add(existing.email.strip().lower())

    mapped_source_cols = {v for v in mapping.values() if v}
    created_leads = []
    skipped_duplicates = 0
    errors = []

    for idx, row in enumerate(rows, start=2):  # 1-indexed header + 1
        name_col = mapping.get('name', '')
        phone_col = mapping.get('phone', '')
        email_col = mapping.get('email', '')
        company_col = mapping.get('company', '')
        source_col = mapping.get('source', '')
        notes_col = mapping.get('notes', '')

        name = row.get(name_col, '').strip() if name_col else ''
        phone = row.get(phone_col, '').strip() if phone_col else ''
        email = row.get(email_col, '').strip() if email_col else ''
        company = row.get(company_col, '').strip() if company_col else ''
        source = row.get(source_col, '').strip() if source_col else ''
        notes = row.get(notes_col, '').strip() if notes_col else ''

        if not name:
            errors.append({'row': idx, 'error': 'Missing required field: name', 'data': row})
            continue

        if email and not EMAIL_RE.match(email):
            errors.append({'row': idx, 'error': f'Invalid email format: {email}', 'data': row})
            continue

        norm_phone = _normalize_phone(phone) if phone else ''
        norm_email = email.lower() if email else ''

        if (norm_phone and norm_phone in existing_phones) or (norm_email and norm_email in existing_emails):
            skipped_duplicates += 1
            continue

        metadata = {}
        for col in columns:
            if col not in mapped_source_cols and row.get(col, ''):
                metadata[col] = row[col]

        if norm_phone:
            existing_phones.add(norm_phone)
        if norm_email:
            existing_emails.add(norm_email)

        created_leads.append(
            Lead(
                tenant=campaign.tenant,
                campaign=campaign,
                name=name,
                phone=phone,
                email=email,
                company=company,
                source=source or 'import',
                call_notes=notes,
                metadata=metadata,
                status='new',
                created_by=actor if getattr(actor, 'is_authenticated', False) else None,
                updated_by=actor if getattr(actor, 'is_authenticated', False) else None,
            )
        )

    with transaction.atomic():
        if created_leads:
            Lead.objects.bulk_create(created_leads)
        log_group_activity(
            group=campaign.group,
            actor=actor,
            action='leads_imported',
            campaign=campaign,
            details={
                'created_count': len(created_leads),
                'skipped_duplicates': skipped_duplicates,
                'error_count': len(errors),
            },
        )

    return {
        'created_count': len(created_leads),
        'skipped_duplicates': skipped_duplicates,
        'error_count': len(errors),
        'errors': errors,
    }
