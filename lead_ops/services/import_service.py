import io
import json
import re

import openpyxl
import pandas as pd
from django.db import transaction

from lead_ops.models import Lead, LeadImportBatch
from lead_ops.services.activity_log import log_group_activity
from lead_ops.services.distribution_service import get_eligible_active_employees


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


def _evaluate_rows(rows, columns, mapping, campaign=None, duplicate_policy='skip'):
    existing_by_phone = {}
    existing_by_email = {}
    if campaign is not None:
        for existing in Lead.objects.filter(campaign=campaign):
            if existing.phone:
                existing_by_phone[_normalize_phone(existing.phone)] = existing
            if existing.email:
                existing_by_email[existing.email.strip().lower()] = existing

    seen_phones = set(existing_by_phone.keys())
    seen_emails = set(existing_by_email.keys())
    mapped_source_cols = {v for v in mapping.values() if v}

    valid_rows = []
    update_rows = []
    duplicate_rows = []
    errors = []

    name_col = mapping.get('name', '')
    phone_col = mapping.get('phone', '')
    email_col = mapping.get('email', '')
    company_col = mapping.get('company', '')
    source_col = mapping.get('source', '')
    notes_col = mapping.get('notes', '')

    for idx, row in enumerate(rows, start=2):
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
        matched_lead = (
            existing_by_phone.get(norm_phone) if norm_phone else None
        ) or (
            existing_by_email.get(norm_email) if norm_email else None
        )
        is_dup = bool(
            matched_lead
            or (norm_phone and norm_phone in seen_phones)
            or (norm_email and norm_email in seen_emails)
        )

        metadata = {}
        for col in columns:
            if col not in mapped_source_cols and row.get(col, ''):
                metadata[col] = row[col]

        parsed = {
            'row': idx,
            'name': name,
            'phone': phone,
            'email': email,
            'company': company,
            'source': source or 'import',
            'notes': notes,
            'metadata': metadata,
        }

        if is_dup and duplicate_policy == 'skip':
            duplicate_rows.append(parsed)
            continue
        if is_dup and duplicate_policy == 'update' and matched_lead is not None:
            update_rows.append((matched_lead, parsed))
            continue

        if norm_phone:
            seen_phones.add(norm_phone)
        if norm_email:
            seen_emails.add(norm_email)
        valid_rows.append(parsed)

    return valid_rows, update_rows, duplicate_rows, errors


def preview_import(uploaded_file, campaign=None, mapping=None, duplicate_policy='skip'):
    if isinstance(mapping, str):
        mapping = json.loads(mapping) if mapping.strip() else {}
    columns, rows = parse_tabular_file(uploaded_file)
    auto_map, unmapped = auto_map_columns(columns)
    effective_mapping = mapping or auto_map
    policy = duplicate_policy if duplicate_policy in ('skip', 'update', 'allow') else 'skip'

    valid_rows, update_rows, duplicate_rows, errors = _evaluate_rows(
        rows, columns, effective_mapping, campaign=campaign, duplicate_policy=policy
    )

    assignment_preview = []
    if campaign is not None:
        members = list(get_eligible_active_employees(campaign.group))
        if members:
            counts = [0] * len(members)
            for idx in range(len(valid_rows)):
                counts[idx % len(members)] += 1
            for emp, cnt in zip(members, counts):
                assignment_preview.append({
                    'employee_id': str(emp.id),
                    'full_name': emp.full_name,
                    'projected_leads': cnt,
                })

    return {
        'columns': columns,
        'mapping': effective_mapping,
        'unmapped_columns': unmapped,
        'duplicate_policy': policy,
        'total_rows': len(rows),
        'valid_new_count': len(valid_rows),
        'update_count': len(update_rows),
        'duplicate_count': len(duplicate_rows),
        'error_count': len(errors),
        'errors': errors[:200],
        'assignment_preview': assignment_preview,
        'sample_rows': rows[:5],
    }


def commit_import(campaign, uploaded_file, mapping, actor, duplicate_policy='skip', file_name=''):
    if isinstance(mapping, str):
        mapping = json.loads(mapping) if mapping.strip() else {}
    columns, rows = parse_tabular_file(uploaded_file)
    if not mapping:
        mapping, _ = auto_map_columns(columns)
    policy = duplicate_policy if duplicate_policy in ('skip', 'update', 'allow') else 'skip'

    valid_rows, update_rows, duplicate_rows, errors = _evaluate_rows(
        rows, columns, mapping, campaign=campaign, duplicate_policy=policy
    )

    actor_user = actor if getattr(actor, 'is_authenticated', False) else None
    with transaction.atomic():
        batch = LeadImportBatch.objects.create(
            tenant=campaign.tenant,
            campaign=campaign,
            uploaded_by=actor_user,
            file_name=(file_name or getattr(uploaded_file, 'name', '') or '')[:255],
            duplicate_policy=policy,
            total_rows=len(rows),
            created_count=len(valid_rows),
            updated_count=len(update_rows),
            skipped_duplicates=len(duplicate_rows),
            error_count=len(errors),
            error_rows_json=errors[:500],
        )

        created_leads = [
            Lead(
                tenant=campaign.tenant,
                campaign=campaign,
                import_batch=batch,
                name=r['name'],
                phone=r['phone'],
                email=r['email'],
                company=r['company'],
                source=r['source'],
                call_notes=r['notes'],
                metadata=r['metadata'],
                status='new',
                created_by=actor_user,
                updated_by=actor_user,
            )
            for r in valid_rows
        ]
        if created_leads:
            Lead.objects.bulk_create(created_leads)

        for existing_lead, r in update_rows:
            existing_lead.name = r['name'] or existing_lead.name
            existing_lead.company = r['company'] or existing_lead.company
            existing_lead.source = r['source'] or existing_lead.source
            if r['notes']:
                existing_lead.call_notes = r['notes']
            if r['metadata']:
                merged_meta = dict(existing_lead.metadata or {})
                merged_meta.update(r['metadata'])
                existing_lead.metadata = merged_meta
            existing_lead.updated_by = actor_user
            existing_lead.save(update_fields=['name', 'company', 'source', 'call_notes', 'metadata', 'updated_by', 'updated_at'])

        log_group_activity(
            group=campaign.group,
            actor=actor,
            action='leads_imported',
            campaign=campaign,
            details={
                'batch_id': str(batch.id),
                'duplicate_policy': policy,
                'created_count': len(created_leads),
                'updated_count': len(update_rows),
                'skipped_duplicates': len(duplicate_rows),
                'error_count': len(errors),
            },
        )

    return {
        'batch_id': str(batch.id),
        'duplicate_policy': policy,
        'created_count': len(created_leads),
        'updated_count': len(update_rows),
        'skipped_duplicates': len(duplicate_rows),
        'error_count': len(errors),
        'errors': errors,
    }
