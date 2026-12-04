from django.db.models.signals import pre_save, post_save, pre_delete, post_delete
from django.dispatch import receiver
from billing.models import PurchaseBillItem, SalesInvoiceItem, SalesInvoice, PurchaseBill, PurchaseOrder, Payment, Customer
from billing.models_sidecar import Quotation, SalesOrder, DeliveryChallan
from django.core.exceptions import ValidationError
from inventory.models import Product, Warehouse, StockPoint
from users.models import ActionLog
from django.db.models import F
from django.db.models.functions import Greatest
from decimal import Decimal
import logging
import threading

logger = logging.getLogger(__name__)
_delete_state = threading.local()


def _get_deleting_challan_invoices():
    if not hasattr(_delete_state, 'challan_invoice_ids'):
        _delete_state.challan_invoice_ids = set()
    return _delete_state.challan_invoice_ids


def _get_pending_revert_so_map():
    if not hasattr(_delete_state, 'pending_so_ids'):
        _delete_state.pending_so_ids = {}
    return _delete_state.pending_so_ids


def _is_challan_controlled_item(instance):
    if getattr(instance, '_skip_stock_deduction', False) or getattr(instance, 'skip_stock_deduction', False):
        return True
    invoice = getattr(instance, 'sales_invoice', None)
    if invoice is not None:
        if getattr(invoice, '_skip_stock_deduction', False) or getattr(invoice, 'is_challan_converted', False):
            return True
        if getattr(invoice, 'pk', None) in _get_deleting_challan_invoices():
            return True
    elif getattr(instance, 'sales_invoice_id', None) in _get_deleting_challan_invoices():
        return True
    return False

# ---------------------------------------------------------
# INVENTORY SIGNALS (Atomic & Delta-Aware)
# ---------------------------------------------------------

def _get_item_effective_qty(instance):
    """
    Calculate total effective quantity in primary product units,
    taking into account quantity, free_quantity, and secondary unit conversion.
    """
    total_qty = (instance.quantity or 0) + (instance.free_quantity or 0)
    product_id = instance.product_id
    if not product_id:
        return total_qty

    try:
        product = Product.objects.only('secondary_unit', 'conversion_factor', 'unit').get(pk=product_id)
        if product.secondary_unit and instance.unit == product.secondary_unit:
            return total_qty * (product.conversion_factor or 1)
    except Product.DoesNotExist:
        pass
    return total_qty


def _get_target_warehouse(parent_doc, user):
    target_wh = getattr(parent_doc, 'warehouse', None)
    if not target_wh:
        target_wh = Warehouse.objects.filter(created_by=user, is_active=True).first()
        if not target_wh:
            target_wh = Warehouse.objects.create(name="Main Warehouse", created_by=user)
    return target_wh


@receiver(pre_save, sender=PurchaseBillItem)
def track_purchase_item_pre_save(sender, instance, **kwargs):
    if instance.pk:
        try:
            old = PurchaseBillItem.objects.select_related('purchase_bill').get(pk=instance.pk)
            instance._old_state = {
                'product_id': old.product_id,
                'batch_id': old.batch_id,
                'effective_qty': _get_item_effective_qty(old),
                'amount': old.amount or 0,
                'warehouse_id': old.purchase_bill.warehouse_id if old.purchase_bill else None,
            }
        except PurchaseBillItem.DoesNotExist:
            instance._old_state = None
    else:
        instance._old_state = None


@receiver(post_save, sender=PurchaseBillItem)
def increase_stock_on_purchase(sender, instance, created, **kwargs):
    qty_to_add = _get_item_effective_qty(instance)
    product_id = instance.product_id
    user = getattr(instance.purchase_bill, 'created_by', None)
    target_warehouse = _get_target_warehouse(instance.purchase_bill, user) if user else None
    old_state = getattr(instance, '_old_state', None)

    if created or not old_state:
        # ATOMIC UPDATE: Increase Product Stock
        Product.objects.filter(pk=product_id).update(stock=F('stock') + qty_to_add)

        # Update StockPoint
        if instance.batch and target_warehouse:
            stock_point, _ = StockPoint.objects.get_or_create(
                batch=instance.batch,
                warehouse=target_warehouse,
                defaults={'quantity': 0}
            )
            StockPoint.objects.filter(pk=stock_point.pk).update(quantity=F('quantity') + qty_to_add)
    else:
        old_product_id = old_state['product_id']
        old_batch_id = old_state['batch_id']
        old_qty = old_state['effective_qty']

        if old_product_id == product_id and old_batch_id == instance.batch_id:
            delta = qty_to_add - old_qty
            if delta != 0:
                Product.objects.filter(pk=product_id).update(stock=F('stock') + delta)
                if instance.batch and target_warehouse:
                    stock_point, _ = StockPoint.objects.get_or_create(
                        batch=instance.batch,
                        warehouse=target_warehouse,
                        defaults={'quantity': 0}
                    )
                    StockPoint.objects.filter(pk=stock_point.pk).update(quantity=F('quantity') + delta)
        else:
            # Revert old
            Product.objects.filter(pk=old_product_id).update(stock=F('stock') - old_qty)
            if old_batch_id and target_warehouse:
                StockPoint.objects.filter(batch_id=old_batch_id, warehouse=target_warehouse).update(
                    quantity=Greatest(F('quantity') - old_qty, 0)
                )
            # Add new
            Product.objects.filter(pk=product_id).update(stock=F('stock') + qty_to_add)
            if instance.batch and target_warehouse:
                stock_point, _ = StockPoint.objects.get_or_create(
                    batch=instance.batch,
                    warehouse=target_warehouse,
                    defaults={'quantity': 0}
                )
                StockPoint.objects.filter(pk=stock_point.pk).update(quantity=F('quantity') + qty_to_add)

    try:
        if not user and instance.product:
            user = getattr(instance.product, 'created_by', None)
        if user:
            from inventory.views import invalidate_tenant_catalog
            tenant_id = getattr(getattr(user, 'active_tenant', user), 'id', None) or getattr(user, 'id', None)
            if tenant_id:
                invalidate_tenant_catalog(tenant_id)
    except Exception:
        pass


@receiver(pre_save, sender=SalesInvoiceItem)
def track_sale_item_pre_save(sender, instance, **kwargs):
    if instance.pk:
        try:
            old = SalesInvoiceItem.objects.select_related('sales_invoice').get(pk=instance.pk)
            instance._old_state = {
                'product_id': old.product_id,
                'batch_id': old.batch_id,
                'effective_qty': _get_item_effective_qty(old),
                'amount': old.amount or 0,
                'warehouse_id': old.sales_invoice.warehouse_id if old.sales_invoice else None,
            }
        except SalesInvoiceItem.DoesNotExist:
            instance._old_state = None
    else:
        instance._old_state = None


def _consume_skip_initial_sale_stock(product_id):
    """
    Products auto-created from billing forms are tagged so the first sale
    does not push stock negative (they should start at 0). Returns True if
    this sale should skip stock deduction.
    """
    if not product_id:
        return False
    try:
        from inventory.models_sidecar import ProductMeta
        meta = ProductMeta.objects.filter(product_id=product_id).first()
        if meta and 'skip_initial_sale_stock' in (meta.tags or []):
            meta.tags = [t for t in (meta.tags or []) if t != 'skip_initial_sale_stock']
            meta.save(update_fields=['tags'])
            return True
    except Exception as e:
        logger.debug("skip_initial_sale_stock check failed: %s", e)
    return False


def _apply_stock_decrease_for_item(instance, qty_to_remove=None):
    """Decrease product/stock-point quantities for a sales invoice line.

    Negative stock / overselling is allowed — never raise into the sale save path.
    """
    try:
        qty_to_remove = _get_item_effective_qty(instance) if qty_to_remove is None else qty_to_remove
        if not qty_to_remove:
            return
        product_id = instance.product_id
        if not product_id:
            return
        user = getattr(instance.sales_invoice, 'created_by', None)
        target_warehouse = _get_target_warehouse(instance.sales_invoice, user) if user else None

        Product.objects.filter(pk=product_id).update(stock=F('stock') - qty_to_remove)
        if instance.batch and target_warehouse:
            stock_point, _ = StockPoint.objects.get_or_create(
                batch=instance.batch,
                warehouse=target_warehouse,
                defaults={'quantity': 0}
            )
            StockPoint.objects.filter(pk=stock_point.pk).update(quantity=F('quantity') - qty_to_remove)
    except Exception as e:
        logger.exception(
            "Stock decrease failed for sales line %s (product=%s); allowing sale to continue: %s",
            getattr(instance, 'pk', None),
            getattr(instance, 'product_id', None),
            e,
        )


def apply_sale_stock_for_invoice(invoice):
    """
    Apply stock deductions when promoting a draft invoice to final.
    Respects skip_initial_sale_stock for products auto-created from invoices.
    """
    if not invoice or getattr(invoice, 'status', None) == 'draft':
        return
    if getattr(invoice, 'is_challan_converted', False):
        return
    items = SalesInvoiceItem.objects.filter(sales_invoice=invoice).select_related('product', 'batch', 'sales_invoice')
    for item in items:
        if not item.product_id:
            continue
        if _is_challan_controlled_item(item):
            continue
        if getattr(getattr(item, 'product', None), '_created_from_invoice', False):
            _consume_skip_initial_sale_stock(item.product_id)
            continue
        if _consume_skip_initial_sale_stock(item.product_id):
            continue
        _apply_stock_decrease_for_item(item)


@receiver(post_save, sender=SalesInvoiceItem)
def decrease_stock_on_sale(sender, instance, created, **kwargs):
    if _is_challan_controlled_item(instance):
        return

    invoice = getattr(instance, 'sales_invoice', None)
    # Draft invoices must not affect inventory
    if invoice is not None and getattr(invoice, 'status', None) == 'draft':
        return

    try:
        product_id = instance.product_id
        if getattr(getattr(instance, 'product', None), '_created_from_invoice', False):
            _consume_skip_initial_sale_stock(product_id)
            return
        if _consume_skip_initial_sale_stock(product_id):
            return

        qty_to_remove = _get_item_effective_qty(instance)
        user = getattr(invoice, 'created_by', None)
        target_warehouse = _get_target_warehouse(invoice, user) if user else None
        old_state = getattr(instance, '_old_state', None)

        if created or not old_state:
            _apply_stock_decrease_for_item(instance, qty_to_remove)
        else:
            old_product_id = old_state['product_id']
            old_batch_id = old_state['batch_id']
            old_qty = old_state['effective_qty']

            if old_product_id == product_id and old_batch_id == instance.batch_id:
                delta = qty_to_remove - old_qty
                if delta != 0:
                    Product.objects.filter(pk=product_id).update(stock=F('stock') - delta)
                    if instance.batch and target_warehouse:
                        stock_point, _ = StockPoint.objects.get_or_create(
                            batch=instance.batch,
                            warehouse=target_warehouse,
                            defaults={'quantity': 0}
                        )
                        StockPoint.objects.filter(pk=stock_point.pk).update(quantity=F('quantity') - delta)
            else:
                # Restore old
                Product.objects.filter(pk=old_product_id).update(stock=F('stock') + old_qty)
                if old_batch_id and target_warehouse:
                    StockPoint.objects.filter(batch_id=old_batch_id, warehouse=target_warehouse).update(
                        quantity=F('quantity') + old_qty
                    )
                # Deduct new
                _apply_stock_decrease_for_item(instance, qty_to_remove)
    except Exception as e:
        logger.exception(
            "decrease_stock_on_sale failed for item %s; sale continues (negative stock allowed): %s",
            getattr(instance, 'pk', None),
            e,
        )


@receiver(post_save, sender=SalesInvoiceItem)
def update_financials_on_sale_item(sender, instance, created, **kwargs):
    if instance.sales_invoice:
        old_state = getattr(instance, '_old_state', None)
        if created or not old_state:
            SalesInvoice.objects.filter(pk=instance.sales_invoice.pk).update(
                total_amount=F('total_amount') + instance.amount
            )
        else:
            old_amount = old_state.get('amount', 0)
            diff = instance.amount - old_amount
            if diff != 0:
                SalesInvoice.objects.filter(pk=instance.sales_invoice.pk).update(
                    total_amount=F('total_amount') + diff
                )


@receiver(post_delete, sender=SalesInvoiceItem)
def revert_financials_on_sale_item_delete(sender, instance, **kwargs):
    if instance.sales_invoice:
        SalesInvoice.objects.filter(pk=instance.sales_invoice.pk).update(
            total_amount=Greatest(F('total_amount') - instance.amount, 0)
        )


@receiver(post_delete, sender=PurchaseBillItem)
def decrease_stock_on_purchase_delete(sender, instance, **kwargs):
    qty_to_revert = _get_item_effective_qty(instance)
    Product.objects.filter(pk=instance.product_id).update(stock=F('stock') - qty_to_revert)
    
    if instance.purchase_bill:
        try:
            bill = instance.purchase_bill
            target_warehouse = _get_target_warehouse(bill, bill.created_by)
            if target_warehouse:
                if instance.batch:
                    StockPoint.objects.filter(
                        batch=instance.batch, 
                        warehouse=target_warehouse
                    ).update(quantity=Greatest(F('quantity') - qty_to_revert, 0))
                else:
                    from inventory.models import ProductBatch
                    default_batch = ProductBatch.objects.filter(product_id=instance.product_id, batch_number='DEFAULT').first()
                    if default_batch:
                        StockPoint.objects.filter(
                            batch=default_batch,
                            warehouse=target_warehouse
                        ).update(quantity=Greatest(F('quantity') - qty_to_revert, 0))
        except Exception as e:
            logger.error("Error reverting StockPoint on Purchase Delete: %s", e)

    try:
        user = getattr(instance.purchase_bill, 'created_by', None) if instance.purchase_bill else None
        if not user and instance.product:
            user = getattr(instance.product, 'created_by', None)
        if user:
            from inventory.views import invalidate_tenant_catalog
            tenant_id = getattr(getattr(user, 'active_tenant', user), 'id', None) or getattr(user, 'id', None)
            if tenant_id:
                invalidate_tenant_catalog(tenant_id)
    except Exception:
        pass


@receiver(post_delete, sender=SalesInvoiceItem)
def increase_stock_on_sale_delete(sender, instance, **kwargs):
    if _is_challan_controlled_item(instance):
        return
    # Draft lines never deducted stock, so do not restore
    if getattr(getattr(instance, 'sales_invoice', None), 'status', None) == 'draft':
        return
    qty_to_restore = _get_item_effective_qty(instance)
    Product.objects.filter(pk=instance.product_id).update(stock=F('stock') + qty_to_restore)

    if instance.batch and instance.sales_invoice:
        try:
            inv = instance.sales_invoice
            target_warehouse = _get_target_warehouse(inv, inv.created_by)
            if target_warehouse:
                StockPoint.objects.filter(
                    batch=instance.batch, 
                    warehouse=target_warehouse
                ).update(quantity=F('quantity') + qty_to_restore)
        except Exception as e:
            logger.error("Error reverting StockPoint on Sale Delete: %s", e)


# ---------------------------------------------------------
# FINANCIAL SIGNALS (Atomic)
# ---------------------------------------------------------

def _recompute_customer_after_commit(customer_id):
    from django.db import transaction
    from billing.balance_sync import recompute_customer_balance
    if not customer_id:
        return
    try:
        transaction.on_commit(lambda: recompute_customer_balance(customer_id))
    except Exception:
        recompute_customer_balance(customer_id)


@receiver(post_save, sender=SalesInvoice)
def update_balance_on_sale(sender, instance, created, **kwargs):
    _recompute_customer_after_commit(instance.customer_id)

@receiver(pre_delete, sender=SalesInvoice)
def prepare_challan_and_stock_on_sale_delete(sender, instance, **kwargs):
    from billing.models_sidecar import DeliveryChallan, SalesOrder
    from billing.sync_service import DocumentSyncService
    from django.db.models import Q

    raw_challan_numbers = [c.strip() for c in (instance.challan_number or '').split(',') if c.strip()]
    challan_numbers = set()
    for num in raw_challan_numbers:
        challan_numbers.add(num)
        clean = num.lstrip('#').strip()
        challan_numbers.add(clean)
        challan_numbers.add(f"#{clean}")

    challan_q = Q(converted_invoice=instance)
    if challan_numbers:
        challan_q |= (
            Q(converted_invoice__isnull=True)
            & Q(challan_number__in=list(challan_numbers))
            & Q(created_by=instance.created_by)
        )

    challans_to_revert = list(DeliveryChallan.objects.filter(challan_q).distinct())
    is_challan_inv = bool(getattr(instance, 'is_challan_converted', False) or challans_to_revert)
    if is_challan_inv:
        _get_deleting_challan_invoices().add(instance.pk)
        DocumentSyncService.revert_challan_invoice_stock(instance)

    so_ids = {c.sales_order_id for c in challans_to_revert if c.sales_order_id}
    if getattr(instance, 'source_sales_order_id', None):
        so_ids.add(instance.source_sales_order_id)
    if instance.po_number:
        so_by_po = SalesOrder.objects.filter(
            order_number=instance.po_number,
            created_by=instance.created_by,
        ).values_list('id', flat=True)
        so_ids.update(so_by_po)

    if so_ids:
        _get_pending_revert_so_map()[instance.pk] = so_ids

    if challans_to_revert:
        DeliveryChallan.objects.filter(id__in=[c.id for c in challans_to_revert]).update(
            is_billed=False,
            status='open',
            converted_invoice=None,
        )


@receiver(post_delete, sender=SalesInvoice)
def revert_balance_and_challans_on_sale_delete(sender, instance, **kwargs):
    from billing.models_sidecar import SalesOrder
    from billing.sequence_service import reconcile_sequence_from_db
    from billing.sync_service import DocumentSyncService

    _get_deleting_challan_invoices().discard(instance.pk)
    so_ids = set(_get_pending_revert_so_map().pop(instance.pk, set()))
    if getattr(instance, 'source_sales_order_id', None):
        so_ids.add(instance.source_sales_order_id)
    if instance.po_number:
        so_by_po = SalesOrder.objects.filter(
            order_number=instance.po_number,
            created_by=instance.created_by,
        ).values_list('id', flat=True)
        so_ids.update(so_by_po)

    if so_ids:
        sos = list(SalesOrder.objects.filter(id__in=so_ids, created_by=instance.created_by))
        if sos:
            DocumentSyncService.reconcile_sales_order_dispatched_state(sos, instance.created_by)

    reconcile_sequence_from_db(instance.created_by, 'sales_invoice')
    _recompute_customer_after_commit(instance.customer_id)


@receiver(post_delete, sender=PurchaseBill)
def revert_purchase_order_on_bill_delete(sender, instance, **kwargs):
    po_id = getattr(instance, 'source_purchase_order_id', None)
    if po_id:
        if not PurchaseBill.objects.filter(source_purchase_order_id=po_id).exists():
            PurchaseOrder.objects.filter(pk=po_id, status='received').update(status='sent')
        return

    bill_num = getattr(instance, 'bill_number', None) or ''
    if bill_num.startswith('PB-') and getattr(instance, 'created_by_id', None):
        for po in PurchaseOrder.objects.filter(created_by_id=instance.created_by_id, status='received'):
            if f"PB-{str(po.id)[:8]}" == bill_num:
                if not PurchaseBill.objects.filter(source_purchase_order_id=po.id).exists():
                    PurchaseOrder.objects.filter(pk=po.id, status='received').update(status='sent')
                break

@receiver(pre_save, sender=Payment)
def track_payment_pre_save(sender, instance, **kwargs):
    if instance.pk:
        try:
            old = Payment.objects.get(pk=instance.pk)
            instance._old_state = {
                'customer_id': old.customer_id,
                'invoice_id': old.invoice_id,
                'amount': old.amount or Decimal('0.00'),
                'mode': old.mode,
                'date': old.date,
                'reference': old.reference,
                'notes': old.notes,
                'supply_kind': old.supply_kind,
                'gst_rate': old.gst_rate,
                'place_of_supply': old.place_of_supply,
            }
        except Payment.DoesNotExist:
            instance._old_state = None
    else:
        instance._old_state = None


@receiver(post_save, sender=Payment)
def update_balance_on_payment(sender, instance, created, **kwargs):
    if instance.invoice_id and getattr(instance.invoice, 'status', None) == 'draft':
        logger.debug(f"Payment {instance.pk} ignored for draft invoice {instance.invoice_id}")
        return

    old_state = getattr(instance, '_old_state', None)

    if created or not old_state:
        # --- NEW PAYMENT CREATED ---
        if instance.customer_id:
            Customer.objects.filter(pk=instance.customer_id).update(
                current_balance=F('current_balance') - instance.amount
            )
            logger.debug(f"Payment {instance.pk} - Decreased customer {instance.customer_id} balance by {instance.amount}")

        if instance.invoice_id:
            SalesInvoice.objects.filter(pk=instance.invoice_id).update(
                amount_paid=F('amount_paid') + instance.amount
            )
            invoice = SalesInvoice.objects.get(pk=instance.invoice_id)
            invoice.refresh_payment_status(save=True)
            logger.debug(f"Invoice {instance.invoice_id} status updated to {invoice.payment_status}")

        # Create ledger entries
        try:
            from ledger.services import AccountingService
            AccountingService.create_payment_received_entries(
                customer=instance.customer,
                amount=instance.amount,
                description=instance.notes or f"Payment received ({instance.get_mode_display()}) - {instance.reference or ''}".strip(' -'),
                date=instance.date,
                user=instance.created_by,
                invoice=instance.invoice,
                payment_id=instance.id,
                payment_mode=instance.mode,
            )
        except Exception as e:
            logger.error(f"Error creating ledger entries for payment: {e}")

    else:
        # --- EXISTING PAYMENT EDITED ---
        old_customer_id = old_state.get('customer_id')
        new_customer_id = instance.customer_id
        old_invoice_id = old_state.get('invoice_id')
        new_invoice_id = instance.invoice_id
        old_amount = Decimal(str(old_state.get('amount') or 0))
        new_amount = Decimal(str(instance.amount or 0))

        # 1. Update Customer Balance
        if old_customer_id == new_customer_id:
            delta = new_amount - old_amount
            if delta != 0 and new_customer_id:
                Customer.objects.filter(pk=new_customer_id).update(
                    current_balance=F('current_balance') - delta
                )
                logger.debug(f"Payment {instance.pk} edit - Customer {new_customer_id} balance adjusted by {-delta}")
        else:
            if old_customer_id:
                Customer.objects.filter(pk=old_customer_id).update(
                    current_balance=F('current_balance') + old_amount
                )
            if new_customer_id:
                Customer.objects.filter(pk=new_customer_id).update(
                    current_balance=F('current_balance') - new_amount
                )
            logger.debug(f"Payment {instance.pk} edit - Swapped customers: {old_customer_id} -> {new_customer_id}")

        # 2. Update Invoice Amount Paid and Payment Status
        if old_invoice_id == new_invoice_id:
            if new_invoice_id:
                delta = new_amount - old_amount
                if delta != 0:
                    SalesInvoice.objects.filter(pk=new_invoice_id).update(
                        amount_paid=Greatest(F('amount_paid') + delta, Decimal('0.00'))
                    )
                    invoice = SalesInvoice.objects.get(pk=new_invoice_id)
                    invoice.refresh_payment_status(save=True)
                    logger.debug(f"Invoice {new_invoice_id} status on edit: {invoice.payment_status}")
        else:
            if old_invoice_id:
                SalesInvoice.objects.filter(pk=old_invoice_id).update(
                    amount_paid=Greatest(F('amount_paid') - old_amount, Decimal('0.00'))
                )
                try:
                    old_inv = SalesInvoice.objects.get(pk=old_invoice_id)
                    old_inv.refresh_payment_status(save=True)
                except SalesInvoice.DoesNotExist:
                    pass

            if new_invoice_id:
                SalesInvoice.objects.filter(pk=new_invoice_id).update(
                    amount_paid=F('amount_paid') + new_amount
                )
                try:
                    new_inv = SalesInvoice.objects.get(pk=new_invoice_id)
                    new_inv.refresh_payment_status(save=True)
                except SalesInvoice.DoesNotExist:
                    pass
            logger.debug(f"Payment {instance.pk} edit - Swapped invoices: {old_invoice_id} -> {new_invoice_id}")

        # 3. Audit trail (R18, Rudra CA): never overwrite/delete posted journals. Post a reversal of what is
        # currently on the books for this receipt (dated as originally posted), then re-post the edited receipt.
        keys = ('customer_id', 'invoice_id', 'amount', 'mode', 'date', 'notes', 'reference',
                'supply_kind', 'gst_rate', 'place_of_supply')
        if any(old_state.get(k) != getattr(instance, k) for k in keys):
            try:
                repost_payment_journals(instance, user=getattr(instance, '_edited_by', None),
                                        reason=getattr(instance, '_edit_reason', None))
            except Exception as e:
                logger.error(f"Error re-posting ledger entries for payment edit: {e}")
                raise


def repost_payment_journals(instance, user=None, reason=None):
    """Reversal dated on the ORIGINAL posting date(s); re-post dated on the corrected (edited) payment date.
    Each new line records entered_by, created_at (auto), correction_of (original entry) and correction_reason."""
    from collections import defaultdict
    from ledger.models import GeneralLedgerEntry
    from ledger.services import AccountingService
    prefix = f"Payment Received {instance.id}"
    lines = GeneralLedgerEntry.objects.filter(reference__startswith=prefix, created_by=instance.created_by)
    version = lines.filter(reference__startswith=f"{prefix} rev ").values('reference').distinct().count() + 1
    reason = (reason or '').strip() or 'Receipt edited'
    user = user if getattr(user, 'pk', None) else None
    lines = list(lines.order_by('created_at'))
    before_ids = {l.id for l in lines}
    originals = [l for l in lines if not l.correction_kind]
    first_original = {}
    for l in originals:
        first_original.setdefault(l.account_id, l)
    net = defaultdict(lambda: Decimal('0'))
    latest = {}
    for l in lines:
        k = (l.account_id, l.date, l.customer_id, l.sales_invoice_id)
        net[k] += (l.debit or 0) - (l.credit or 0)
        if l.correction_kind != 'reversal':
            latest[k] = l  # the entry currently in force for this key
    for (account_id, d, customer_id, sales_invoice_id), bal in net.items():
        if bal == 0:
            continue
        GeneralLedgerEntry.objects.create(
            account_id=account_id, date=d, customer_id=customer_id, sales_invoice_id=sales_invoice_id,
            payment=instance, created_by=instance.created_by, reference=f"{prefix} rev {version}",
            debit=-bal if bal < 0 else 0, credit=bal if bal > 0 else 0,
            description=f"Reversal: {reason} (version {version})",
            entered_by=user, correction_kind='reversal', correction_of=latest.get((account_id, d, customer_id, sales_invoice_id)),
            correction_reason=reason)
    AccountingService.create_payment_received_entries(
        customer=instance.customer,
        amount=instance.amount,
        description=instance.notes or f"Payment received ({instance.get_mode_display()}) - {instance.reference or ''}".strip(' -'),
        date=instance.date,
        user=instance.created_by,
        invoice=instance.invoice,
        payment_id=instance.id,
        payment_mode=instance.mode,
    )
    any_original = originals[0] if originals else None
    for l in GeneralLedgerEntry.objects.filter(reference__startswith=prefix, created_by=instance.created_by
                                               ).exclude(id__in=before_ids).exclude(correction_kind='reversal'):
        l.entered_by = user
        l.correction_kind = 'repost'
        l.correction_of = first_original.get(l.account_id) or any_original
        l.correction_reason = reason
        l.save(update_fields=['entered_by', 'correction_kind', 'correction_of', 'correction_reason'])


@receiver(post_delete, sender=Payment)
def revert_balance_on_payment_delete(sender, instance, **kwargs):
    if instance.customer_id:
        if instance.invoice_id and getattr(instance.invoice, 'status', None) == 'draft':
            logger.debug(f"Payment deletion ignored for draft invoice {instance.invoice_id}")
            return

        Customer.objects.filter(pk=instance.customer_id).update(
            current_balance=F('current_balance') + instance.amount
        )
        logger.debug(f"Payment deletion - Reverted customer balance by {instance.amount}")

        if instance.invoice_id:
            SalesInvoice.objects.filter(pk=instance.invoice_id).update(
                amount_paid=Greatest(F('amount_paid') - instance.amount, Decimal('0.00'))
            )
            try:
                invoice = SalesInvoice.objects.get(pk=instance.invoice_id)
                invoice.refresh_payment_status(save=True)
                logger.debug(f"Invoice {instance.invoice_id} status on delete: {invoice.payment_status}")
            except SalesInvoice.DoesNotExist:
                pass

        # Clean up General Ledger entries
        try:
            from ledger.models import GeneralLedgerEntry
            GeneralLedgerEntry.objects.filter(reference__startswith=f"Payment Received {instance.id}").delete()
            logger.debug(f"Deleted ledger entries for deleted payment {instance.id}")
        except Exception as e:
            logger.error(f"Error deleting ledger entries for payment delete: {e}")

@receiver(post_save, sender=SalesInvoice)
def check_credit_limit_pre_save(sender, instance, created, **kwargs):
    # Enforced in Serializer
    pass


# ---------------------------------------------------------
# ACCOUNTING / LEDGER SIGNALS
# ---------------------------------------------------------

@receiver(post_save, sender=SalesInvoiceItem)
def create_sales_invoice_accounting_entries(sender, instance, created, **kwargs):
    # Ledger rebuild is now done once per invoice save in the serializer.
    return

@receiver(post_save, sender=SalesInvoice)
def create_sales_invoice_accounting_entries_fallback(sender, instance, created, **kwargs):
    if created:
        pass 

@receiver(post_save, sender=PurchaseBillItem)
def create_purchase_bill_accounting_entries(sender, instance, created, **kwargs):
    # Ledger rebuild is now done once per bill save in the serializer.
    return

@receiver(post_save, sender=PurchaseBill)  
def create_purchase_bill_accounting_entries_fallback(sender, instance, created, **kwargs):
    return


def _reconcile_document_sequence(instance, document_type):
    from billing.sequence_service import reconcile_sequence_from_db
    reconcile_sequence_from_db(getattr(instance, 'created_by', None), document_type)


@receiver(post_delete, sender=PurchaseBill)
def reconcile_purchase_bill_sequence(sender, instance, **kwargs):
    _reconcile_document_sequence(instance, 'purchase_bill')


@receiver(post_delete, sender=PurchaseOrder)
def reconcile_purchase_order_sequence(sender, instance, **kwargs):
    _reconcile_document_sequence(instance, 'purchase_order')


@receiver(post_delete, sender=Quotation)
def reconcile_quotation_sequence(sender, instance, **kwargs):
    _reconcile_document_sequence(instance, 'quotation')


@receiver(post_delete, sender=SalesOrder)
def reconcile_sales_order_sequence(sender, instance, **kwargs):
    _reconcile_document_sequence(instance, 'sales_order')


@receiver(post_delete, sender=DeliveryChallan)
def reconcile_delivery_challan_sequence(sender, instance, **kwargs):
    _reconcile_document_sequence(instance, 'delivery_challan')


# UAT P1 item 2 (Rudra CA): credit notes reduce what the customer owes. Recompute the stored
# balance from the shared formula after the CN (and its items/total) is committed.
from billing.models_returns import CreditNote as _CreditNote  # noqa: E402


@receiver(post_save, sender=_CreditNote)
def recompute_balance_on_credit_note_save(sender, instance, **kwargs):
    _recompute_customer_after_commit(instance.customer_id)


@receiver(post_delete, sender=_CreditNote)
def recompute_balance_on_credit_note_delete(sender, instance, **kwargs):
    _recompute_customer_after_commit(instance.customer_id)
