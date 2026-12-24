"""Reconciliation tasks for PeriOne E-Way Bill and e-Invoice submissions stuck in 'submitting'."""
import logging
from datetime import timedelta

from celery import shared_task
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from billing.models_sidecar import EInvoice, EWayBill

from .client import PeriOneAPIError
from .compliance_service import _parse_perione_dt
from .gateway import PeriOneGateway

logger = logging.getLogger(__name__)


def _reconcile_single_ewb(ewb: EWayBill) -> str:
    """Query NIC for an EWB stuck in 'submitting' and finalize to 'generated' or 'failed'."""
    if ewb.invoice_id and ewb.invoice:
        doc_no = ewb.invoice.invoice_number
    elif ewb.delivery_challan_id and ewb.delivery_challan:
        doc_no = ewb.delivery_challan.challan_number
    elif ewb.stock_transfer_id and ewb.stock_transfer:
        doc_no = str(getattr(ewb.stock_transfer, 'transfer_number', '') or ewb.stock_transfer_id)[:16]
    else:
        return 'skipped'

    gw = PeriOneGateway(ewb.created_by)
    try:
        res = gw.get_eway_bill_by_consigner_doc(
            ewb.doc_type or 'INV',
            doc_no,
            reference_model='EWayBill',
            reference_id=str(ewb.id),
        )
        data = res.get('data') or res
        ewb_no = str(data.get('ewayBillNo') or '').strip()
        if ewb_no:
            gen_dt = _parse_perione_dt(data.get('ewayBillDate')) or timezone.now()
            valid_dt = _parse_perione_dt(data.get('validUpto')) or (gen_dt + timedelta(days=1))
            with transaction.atomic():
                EWayBill.objects.filter(pk=ewb.pk, status='submitting').update(
                    eway_bill_number=ewb_no,
                    generated_at=gen_dt,
                    valid_until=valid_dt,
                    status='generated',
                    last_error='',
                    raw_response=res,
                    version=F('version') + 1,
                    updated_at=timezone.now(),
                )
            return 'generated'
    except PeriOneAPIError as exc:
        if exc.is_timeout or exc.status_code >= 500:
            # Transient outage — keep in 'submitting' for next sweep
            return 'deferred'
        # Definitive not-found / 4xx from NIC: safe to mark failed and refund credit if live
        cfg = gw.get_or_create_config()
        with transaction.atomic():
            updated = EWayBill.objects.filter(pk=ewb.pk, status='submitting').update(
                status='failed',
                last_error=f'Reconciled as not created on NIC: {exc.message}'[:1000],
                version=F('version') + 1,
                updated_at=timezone.now(),
            )
            if updated and not ewb.is_demo:
                gw.refund_credit(cfg, reserved=True)
        return 'failed'

    return 'deferred'


def _reconcile_single_einvoice(einv: EInvoice) -> str:
    """Query NIC IRP for an e-Invoice stuck in 'submitting' and finalize to 'generated' or 'failed'."""
    invoice = einv.invoice
    if not invoice:
        return 'skipped'

    doc_date = invoice.invoice_date.strftime('%d/%m/%Y')
    gw = PeriOneGateway(einv.created_by)
    try:
        res = gw.get_irn_by_doc_details(
            'INV',
            invoice.invoice_number,
            doc_date,
            reference_model='EInvoice',
            reference_id=str(einv.id),
        )
        data = res.get('data') or res.get('Data') or res
        irn = str(data.get('Irn') or data.get('irn') or '').strip()
        if irn:
            with transaction.atomic():
                EInvoice.objects.filter(pk=einv.pk, status='submitting').update(
                    irn=irn,
                    ack_number=str(data.get('AckNo') or data.get('ack_no') or ''),
                    ack_date=_parse_perione_dt(data.get('AckDt')) or timezone.now(),
                    signed_invoice=data.get('SignedInvoice') or {},
                    qr_code_data=str(data.get('SignedQRCode') or ''),
                    status='generated',
                    last_error='',
                    version=F('version') + 1,
                    updated_at=timezone.now(),
                )
            return 'generated'
    except PeriOneAPIError as exc:
        if exc.is_timeout or exc.status_code >= 500:
            return 'deferred'
        cfg = gw.get_or_create_config()
        with transaction.atomic():
            updated = EInvoice.objects.filter(pk=einv.pk, status='submitting').update(
                status='failed',
                last_error=f'Reconciled as not created on NIC IRP: {exc.message}'[:1000],
                version=F('version') + 1,
                updated_at=timezone.now(),
            )
            if updated and not einv.is_demo:
                gw.refund_credit(cfg, reserved=True)
        return 'failed'

    return 'deferred'


def reconcile_stuck_submissions(older_than_seconds: int = 60, batch_size: int = 50) -> dict[str, dict[str, int]]:
    """Sweep EWayBill and EInvoice rows stuck in 'submitting' past the timeout window."""
    cutoff = timezone.now() - timedelta(seconds=max(30, int(older_than_seconds)))
    summary = {
        'eway_bills': {'generated': 0, 'failed': 0, 'deferred': 0, 'skipped': 0},
        'einvoices': {'generated': 0, 'failed': 0, 'deferred': 0, 'skipped': 0},
    }

    stuck_ewbs = (
        EWayBill.objects.select_related('created_by', 'invoice', 'delivery_challan', 'stock_transfer')
        .filter(status='submitting', updated_at__lt=cutoff)
        .order_by('updated_at')[:batch_size]
    )
    for ewb in stuck_ewbs:
        outcome = _reconcile_single_ewb(ewb)
        summary['eway_bills'][outcome] = summary['eway_bills'].get(outcome, 0) + 1

    stuck_einvs = (
        EInvoice.objects.select_related('created_by', 'invoice')
        .filter(status='submitting', updated_at__lt=cutoff)
        .order_by('updated_at')[:batch_size]
    )
    for einv in stuck_einvs:
        outcome = _reconcile_single_einvoice(einv)
        summary['einvoices'][outcome] = summary['einvoices'].get(outcome, 0) + 1

    return summary


@shared_task(ignore_result=True)
def reconcile_stuck_perione_submissions(older_than_seconds: int = 60, batch_size: int = 50):
    """Celery task to reconcile stuck 'submitting' PeriOne EWB & e-Invoice rows."""
    result = reconcile_stuck_submissions(older_than_seconds=older_than_seconds, batch_size=batch_size)
    logger.info('PeriOne reconciliation complete: %s', result)
    return result
