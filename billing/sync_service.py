import logging
from decimal import Decimal
import threading
from django.db import transaction
from django.db.models import F

logger = logging.getLogger(__name__)


class ChallanStockConfirmationRequired(Exception):
    """Raised when a challan-converted invoice reduces qty below challan qty without confirmation."""

    def __init__(self, warnings, message=None):
        self.warnings = warnings
        self.message = message or (
            "Invoice quantity is less than the linked Delivery Challan quantity. "
            "Please confirm to add the difference back to stock."
        )
        super().__init__(self.message)


class DocumentSyncService:
    """
    Document item management and calculation service for billing documents.

    Converted documents are isolated from each other: editing a converted
    document never alters the source document's content (items, quantities,
    prices, or totals), and editing a source document never overwrites
    already-converted documents.
    """

    @classmethod
    def calculate_line_amount(cls, quantity, price, discount=0, tax=0):
        """Amount = (Unit Price × Qty) − Disc%. Tax is not included in line amount."""
        qty = Decimal(str(quantity or 0))
        unit_price = Decimal(str(price or 0))
        disc_rate = Decimal(str(discount or 0))

        base = qty * unit_price
        disc_amt = (base * disc_rate) / Decimal('100')
        taxable = base - disc_amt
        return taxable.quantize(Decimal('0.01'))

    @classmethod
    def calculate_line_tax(cls, quantity, price, discount=0, tax=0):
        taxable = cls.calculate_line_amount(quantity, price, discount)
        tax_rate = Decimal(str(tax or 0))
        return ((taxable * tax_rate) / Decimal('100')).quantize(Decimal('0.01'))

    @classmethod
    def calculate_line_gross(cls, quantity, price, discount=0, tax=0):
        return (
            cls.calculate_line_amount(quantity, price, discount)
            + cls.calculate_line_tax(quantity, price, discount, tax)
        ).quantize(Decimal('0.01'))

    @classmethod
    def process_additional_charges(cls, charges, is_tax_locked=False):
        """
        Validates, normalizes, and computes taxes for additional/miscellaneous charges.
        Returns: (sanitized_charges_list, total_taxable, total_tax, total_gross)
        """
        if not charges or not isinstance(charges, list):
            return [], Decimal('0.00'), Decimal('0.00'), Decimal('0.00')

        sanitized = []
        total_taxable = Decimal('0.00')
        total_tax = Decimal('0.00')

        for item in charges:
            if not isinstance(item, dict):
                continue
            name = str(item.get('name') or '').strip()
            if not name:
                name = 'Miscellaneous Expense'
            try:
                amt = Decimal(str(item.get('amount') or '0')).quantize(Decimal('0.01'))
            except Exception:
                amt = Decimal('0.00')
            if amt <= Decimal('0.00'):
                continue

            if is_tax_locked:
                tax_rate = Decimal('0.00')
            else:
                try:
                    tax_rate = Decimal(str(item.get('tax_rate') or '0')).quantize(Decimal('0.01'))
                except Exception:
                    tax_rate = Decimal('0.00')

            tax_amt = ((amt * tax_rate) / Decimal('100')).quantize(Decimal('0.01'))
            gross = amt + tax_amt

            total_taxable += amt
            total_tax += tax_amt

            sanitized.append({
                'id': str(item.get('id') or ''),
                'name': name,
                'amount': float(amt),
                'tax_rate': float(tax_rate),
                'tax_amount': float(tax_amt),
                'total': float(gross),
            })

        total_gross = total_taxable + total_tax
        return sanitized, total_taxable, total_tax, total_gross

    @classmethod
    def recalculate_document_total(cls, document):
        """Recalculates total_amount from items and additional charges, updating document."""
        if hasattr(document, '_prefetched_objects_cache'):
            document._prefetched_objects_cache.clear()

        items = list(document.items.all())
        total = Decimal('0.00')
        for item in items:
            if getattr(item, 'row_type', 'item') == 'note':
                continue
            total += cls.calculate_line_gross(
                getattr(item, 'quantity', 0),
                getattr(item, 'price', 0),
                getattr(item, 'discount', 0),
                getattr(item, 'tax', 0),
            )

        charges = getattr(document, 'additional_charges', [])
        _, _, _, charges_gross = cls.process_additional_charges(charges)
        total += charges_gross

        existing_round_off = Decimal(str(getattr(document, 'round_off', 0) or 0))
        has_round_off_field = hasattr(document, 'round_off')
        if has_round_off_field and existing_round_off != 0:
            from billing.round_off import compute_round_off
            document.total_amount, document.round_off = compute_round_off(total, apply=True)
        else:
            document.total_amount = total.quantize(Decimal('0.01'))

        # Save without triggering full clean/signals
        update_fields = ['total_amount']
        if has_round_off_field and existing_round_off != 0:
            update_fields.append('round_off')
        if hasattr(document, 'refresh_payment_status'):
            document.refresh_payment_status(save=False)
            update_fields.append('payment_status')

        valid_fields = [f for f in update_fields if hasattr(document, f)]
        document.save(update_fields=valid_fields)
        db_updates = {'total_amount': document.total_amount}
        if 'round_off' in valid_fields:
            db_updates['round_off'] = document.round_off
        document.__class__.objects.filter(pk=document.pk).update(**db_updates)
        return document.total_amount

    @classmethod
    def get_connected_documents(cls, document):
        """
        Returns a dict of {'upstream': [...], 'downstream': [...]} documents
        connected to the given document.
        """
        from billing.models import SalesInvoice, PurchaseOrder
        from billing.models_sidecar import Quotation, SalesOrder, DeliveryChallan

        upstream = []
        downstream = []

        if isinstance(document, SalesInvoice):
            # Upstream: Delivery Challans converted into this invoice
            challans = list(document.source_delivery_challans.all())
            upstream.extend(challans)

            # Upstream: Direct Sales Order (if converted from SO directly or linked via challans)
            if getattr(document, 'source_sales_order', None):
                if document.source_sales_order not in upstream:
                    upstream.append(document.source_sales_order)
            elif document.po_number:
                so = SalesOrder.objects.filter(order_number=document.po_number, created_by=document.created_by).first()
                if so and so not in upstream:
                    upstream.append(so)

        elif isinstance(document, DeliveryChallan):
            # Upstream: Sales Order
            if getattr(document, 'sales_order', None):
                upstream.append(document.sales_order)

            # Downstream: Converted Sales Invoice
            if getattr(document, 'converted_invoice', None):
                downstream.append(document.converted_invoice)

        elif isinstance(document, SalesOrder):
            # Upstream: Quotation
            if getattr(document, 'source_quotation', None):
                upstream.append(document.source_quotation)

            # Downstream: Delivery Challans (related_name='delivery_challans')
            challans = list(document.delivery_challans.all())
            downstream.extend(challans)

            # Downstream: Invoices
            invoices = list(document.sales_invoices.all())
            for inv in invoices:
                if inv not in downstream:
                    downstream.append(inv)

            # Downstream: Purchase Orders
            pos = list(document.purchase_orders.all())
            downstream.extend(pos)

        elif isinstance(document, Quotation):
            # Downstream: Sales Orders
            orders = list(document.sales_orders.all())
            downstream.extend(orders)

        elif isinstance(document, PurchaseOrder):
            # Upstream: Sales Order
            if getattr(document, 'source_sales_order', None):
                upstream.append(document.source_sales_order)

        return {'upstream': upstream, 'downstream': downstream}

    @classmethod
    def sync_document_items(cls, document, incoming_items_data, user=None):
        """
        Updates document items using a diff algorithm (Update, Delete, Add)
        preserving row IDs and source_item_id relationships, without propagating
        content edits to upstream or downstream converted documents.
        """
        from inventory.models import Product
        from billing.models import SalesInvoice
        from billing.models_sidecar import DeliveryChallan

        if hasattr(document, '_prefetched_objects_cache'):
            document._prefetched_objects_cache.clear()

        is_challan_invoice = isinstance(document, SalesInvoice) and (
            getattr(document, 'is_challan_converted', False)
            or document.source_delivery_challans.exists()
        )

        existing_items = list(document.items.all())
        existing_by_id = {str(item.id): item for item in existing_items}
        existing_by_source_id = {str(item.source_item_id): item for item in existing_items if getattr(item, 'source_item_id', None)}
        ItemModel = document.items.model
        has_sort_order = hasattr(ItemModel, 'sort_order')

        matched_existing_ids = set()
        to_update = []  # list of (existing_item, new_data)
        to_create = []  # list of new_data

        for idx, raw_entry in enumerate(incoming_items_data):
            entry = dict(raw_entry)
            if has_sort_order:
                entry['sort_order'] = idx
            item_id = str(entry.get('id') or '') if entry.get('id') else None
            source_id = str(entry.get('source_item_id') or '') if entry.get('source_item_id') else None

            matched_item = None
            if item_id and item_id in existing_by_id and item_id not in matched_existing_ids:
                matched_item = existing_by_id[item_id]
            elif source_id and source_id in existing_by_source_id and str(existing_by_source_id[source_id].id) not in matched_existing_ids:
                matched_item = existing_by_source_id[source_id]
            elif entry.get('product'):
                prod_val = entry.get('product')
                prod_id = getattr(prod_val, 'id', None) or prod_val
                candidates = [
                    ei for ei in existing_items
                    if (ei.product_id == prod_id or str(ei.product_id) == str(prod_id))
                    and str(ei.id) not in matched_existing_ids
                ]
                if len(candidates) == 1:
                    matched_item = candidates[0]

            if matched_item:
                matched_existing_ids.add(str(matched_item.id))
                to_update.append((matched_item, entry))
            else:
                to_create.append(entry)

        to_delete = [item for item in existing_items if str(item.id) not in matched_existing_ids]

        # 1. Apply Updates
        for item, new_data in to_update:
            old_qty = getattr(item, 'quantity', 0)
            old_free_qty = getattr(item, 'free_quantity', 0)

            # Update scalar fields
            if 'quantity' in new_data:
                item.quantity = new_data['quantity']
            if 'free_quantity' in new_data and hasattr(item, 'free_quantity'):
                item.free_quantity = new_data['free_quantity']
            if 'price' in new_data:
                item.price = Decimal(str(new_data['price']))
            if 'discount' in new_data:
                item.discount = Decimal(str(new_data['discount']))
            if 'tax' in new_data:
                item.tax = Decimal(str(new_data['tax']))
            if 'unit' in new_data and new_data['unit'] is not None:
                item.unit = new_data['unit']
            if 'description' in new_data and new_data['description'] is not None:
                item.description = new_data['description']
            if 'hsn_sac_code' in new_data and hasattr(item, 'hsn_sac_code') and new_data['hsn_sac_code'] is not None:
                item.hsn_sac_code = new_data['hsn_sac_code']
            if 'source_item_id' in new_data and hasattr(item, 'source_item_id') and new_data['source_item_id']:
                item.source_item_id = str(new_data['source_item_id'])
            if hasattr(item, 'sort_order'):
                try:
                    item.sort_order = int(new_data.get('sort_order') or 0)
                except (TypeError, ValueError):
                    item.sort_order = 0

            # Recalculate item line amount
            item.amount = cls.calculate_line_amount(
                quantity=item.quantity,
                price=item.price,
                discount=item.discount,
                tax=item.tax
            )

            # Stock adjustments if document manages stock directly (e.g. DeliveryChallan)
            if isinstance(document, DeliveryChallan) and item.product_id:
                new_qty = (item.quantity or 0) + (getattr(item, 'free_quantity', 0) or 0)
                delta = new_qty - (old_qty + old_free_qty)
                if delta != 0:
                    Product.objects.filter(pk=item.product_id).update(stock=F('stock') - delta)
                    if getattr(item, 'batch_id', None) and getattr(document, 'warehouse_id', None):
                        from inventory.models import StockPoint
                        sp, _ = StockPoint.objects.get_or_create(
                            batch_id=item.batch_id, warehouse_id=document.warehouse_id, defaults={'quantity': 0}
                        )
                        StockPoint.objects.filter(pk=sp.pk).update(quantity=F('quantity') - delta)

            item.save()

        # 2. Apply Deletions
        for item in to_delete:
            if isinstance(document, DeliveryChallan) and item.product_id:
                restore_qty = (item.quantity or 0) + (getattr(item, 'free_quantity', 0) or 0)
                if restore_qty > 0:
                    Product.objects.filter(pk=item.product_id).update(stock=F('stock') + restore_qty)
                    if getattr(item, 'batch_id', None) and getattr(document, 'warehouse_id', None):
                        from inventory.models import StockPoint
                        sp, _ = StockPoint.objects.get_or_create(
                            batch_id=item.batch_id, warehouse_id=document.warehouse_id, defaults={'quantity': 0}
                        )
                        StockPoint.objects.filter(pk=sp.pk).update(quantity=F('quantity') + restore_qty)

            item.delete()

        # 3. Apply Creations
        for new_data in to_create:
            clean_data = dict(new_data)
            clean_data.pop('id', None)
            clean_data.pop('applied_scheme', None)
            clean_data.pop('product_detail', None)
            clean_data.pop('is_scheme_bonus', None)
            clean_data.pop('product_name', None)
            clean_data.pop('product_description', None)
            clean_data.pop('confirm_create_product', None)
            clean_data.pop('fulfillment_status', None)
            clean_data.pop('pending_quantity', None)
            clean_data.pop('skip_stock_deduction', None)

            # Resolve product
            prod_val = clean_data.get('product')
            if isinstance(prod_val, str) and prod_val.strip():
                try:
                    import uuid
                    uuid_obj = uuid.UUID(prod_val)
                    tenant = getattr(document, 'created_by', user)
                    prod_obj = Product.objects.filter(id=uuid_obj, created_by=tenant).first()
                    clean_data['product'] = prod_obj
                except ValueError:
                    tenant = getattr(document, 'created_by', user)
                    prod_obj = Product.objects.filter(name__iexact=prod_val, created_by=tenant).first()
                    clean_data['product'] = prod_obj

            is_note = clean_data.get('row_type') == 'note' or (not clean_data.get('product') and clean_data.get('description'))
            if is_note:
                clean_data['row_type'] = 'note'
                clean_data['product'] = None
                clean_data['quantity'] = 0
                clean_data['price'] = Decimal('0.00')
                clean_data['discount'] = Decimal('0.00')
                clean_data['tax'] = Decimal('0.00')
                clean_data['amount'] = Decimal('0.00')
            else:
                qty = clean_data.get('quantity', 1) or 1
                price = Decimal(str(clean_data.get('price', 0) or 0))
                discount = Decimal(str(clean_data.get('discount', 0) or 0))
                tax = Decimal(str(clean_data.get('tax', 0) or 0))
                clean_data['amount'] = cls.calculate_line_amount(qty, price, discount, tax)
            if has_sort_order:
                try:
                    clean_data['sort_order'] = int(clean_data.get('sort_order') or 0)
                except (TypeError, ValueError):
                    clean_data['sort_order'] = 0
            else:
                clean_data.pop('sort_order', None)

            if is_challan_invoice and hasattr(ItemModel, 'skip_stock_deduction'):
                clean_data['skip_stock_deduction'] = True

            # Determine FK field name for document (order, challan, sales_invoice, etc.)
            fk_field = None
            for field in ItemModel._meta.fields:
                if field.is_relation and isinstance(document, field.related_model):
                    fk_field = field.name
                    break

            if fk_field:
                clean_data[fk_field] = document

            created_item = ItemModel.objects.create(**clean_data)

            if isinstance(document, DeliveryChallan) and created_item.product_id:
                deduct_qty = (created_item.quantity or 0) + (getattr(created_item, 'free_quantity', 0) or 0)
                if deduct_qty > 0:
                    Product.objects.filter(pk=created_item.product_id).update(stock=F('stock') - deduct_qty)
                    if getattr(created_item, 'batch_id', None) and getattr(document, 'warehouse_id', None):
                        from inventory.models import StockPoint
                        sp, _ = StockPoint.objects.get_or_create(
                            batch_id=created_item.batch_id, warehouse_id=document.warehouse_id, defaults={'quantity': 0}
                        )
                        StockPoint.objects.filter(pk=sp.pk).update(quantity=F('quantity') - deduct_qty)

        # 4. Recalculate Document Total
        cls.recalculate_document_total(document)

        # 5. Converted documents remain isolated; only update SalesOrder dispatch metrics on DeliveryChallan edits
        if isinstance(document, DeliveryChallan) and getattr(document, 'sales_order_id', None):
            cls.reconcile_sales_order_dispatched_state(document.sales_order, tenant=document.created_by)

        return document

    @staticmethod
    def _effective_item_qty(quantity, free_quantity, unit, product):
        qty = Decimal(str(quantity or 0)) + Decimal(str(free_quantity or 0))
        if product and getattr(product, 'secondary_unit', None) and unit == product.secondary_unit:
            qty = qty * Decimal(str(getattr(product, 'conversion_factor', None) or 1))
        return qty

    @classmethod
    def get_challan_item_totals(cls, invoice):
        """Returns aggregated effective quantities per product across all linked DeliveryChallans."""
        totals = {}
        challans = list(invoice.source_delivery_challans.prefetch_related('items__product'))
        for challan in challans:
            for item in challan.items.all():
                if getattr(item, 'row_type', 'item') == 'note' or not item.product_id:
                    continue
                pid = str(item.product_id)
                eff = cls._effective_item_qty(item.quantity, getattr(item, 'free_quantity', 0), item.unit, item.product)
                if pid not in totals:
                    totals[pid] = {
                        'product_id': pid,
                        'product_name': item.product.name if item.product else pid,
                        'quantity': Decimal('0'),
                    }
                totals[pid]['quantity'] += eff
        return totals

    @classmethod
    def reconcile_challan_invoice_stock(
        cls,
        invoice,
        incoming_items=None,
        confirm_stock_reduction=False,
        dry_run=False,
    ):
        """
        Reconciles stock differences between linked DeliveryChallan(s) and a converted SalesInvoice
        aggregated per product (supporting consolidation of duplicate lines from multiple challans).
        - If invoice qty == challan qty: no stock impact.
        - If invoice qty > challan qty: deducts extra difference from Product stock.
        - If invoice qty < challan qty: raises ChallanStockConfirmationRequired unless confirmed,
          then restores the difference to Product stock.
        """
        from inventory.models import Product, StockPoint
        from billing.models import SalesInvoice

        if not (getattr(invoice, 'is_challan_converted', False) or invoice.source_delivery_challans.exists()):
            return []
        if getattr(invoice, 'status', None) == 'draft':
            return []

        challan_totals = cls.get_challan_item_totals(invoice)
        invoice_totals = {}
        invoice_batches = {}  # pid -> set of batch_ids

        if incoming_items is not None:
            raw_prod_refs = []
            for entry in incoming_items:
                if (entry.get('row_type') or 'item') == 'note':
                    continue
                p_val = entry.get('product')
                if p_val:
                    raw_prod_refs.append(getattr(p_val, 'id', None) or p_val)
            products_by_id = {
                str(p.id): p for p in Product.objects.filter(id__in=[r for r in raw_prod_refs if r])
            } if raw_prod_refs else {}
            for entry in incoming_items:
                if (entry.get('row_type') or 'item') == 'note':
                    continue
                p_val = entry.get('product')
                if not p_val:
                    continue
                pid = str(getattr(p_val, 'id', None) or p_val)
                prod = p_val if hasattr(p_val, 'secondary_unit') else products_by_id.get(pid)
                eff = cls._effective_item_qty(
                    entry.get('quantity', 0),
                    entry.get('free_quantity', 0),
                    entry.get('unit'),
                    prod,
                )
                if pid not in invoice_totals:
                    invoice_totals[pid] = {
                        'product_name': getattr(prod, 'name', None) or pid,
                        'quantity': Decimal('0'),
                    }
                invoice_totals[pid]['quantity'] += eff
                b_val = entry.get('batch')
                b_id = getattr(b_val, 'id', None) or b_val
                if b_id:
                    invoice_batches.setdefault(pid, set()).add(str(b_id))
        else:
            for item in invoice.items.select_related('product').all():
                if getattr(item, 'row_type', 'item') == 'note' or not item.product_id:
                    continue
                pid = str(item.product_id)
                eff = cls._effective_item_qty(item.quantity, getattr(item, 'free_quantity', 0), item.unit, item.product)
                if pid not in invoice_totals:
                    invoice_totals[pid] = {
                        'product_name': item.product.name if item.product else pid,
                        'quantity': Decimal('0'),
                    }
                invoice_totals[pid]['quantity'] += eff
                if getattr(item, 'batch_id', None):
                    invoice_batches.setdefault(pid, set()).add(str(item.batch_id))

        prev_applied_map = dict(getattr(invoice, 'challan_stock_applied', None) or {})
        all_pids = sorted(set(challan_totals.keys()) | set(invoice_totals.keys()) | set(prev_applied_map.keys()))

        warnings = []
        deltas = []
        new_applied = {}

        for pid in all_pids:
            challan_qty = challan_totals[pid]['quantity'] if pid in challan_totals else Decimal('0')
            inv_qty = invoice_totals[pid]['quantity'] if pid in invoice_totals else Decimal('0')
            target_applied = inv_qty - challan_qty
            prev_applied = Decimal(str(prev_applied_map.get(pid) or '0'))
            delta = target_applied - prev_applied

            prod_name = (
                (invoice_totals.get(pid) or {}).get('product_name')
                or (challan_totals.get(pid) or {}).get('product_name')
                or pid
            )

            if inv_qty < challan_qty and target_applied < prev_applied:
                warnings.append({
                    'product_id': pid,
                    'product_name': prod_name,
                    'challan_qty': float(challan_qty),
                    'invoice_qty': float(inv_qty),
                    'difference': float(challan_qty - inv_qty),
                    'stock_restore_qty': float(prev_applied - target_applied),
                })

            if target_applied != 0:
                new_applied[pid] = str(target_applied)
            if delta != 0:
                deltas.append((pid, delta))

        if warnings and not confirm_stock_reduction:
            raise ChallanStockConfirmationRequired(warnings)

        if dry_run:
            return warnings

        warehouse_id = getattr(invoice, 'warehouse_id', None)
        for pid, delta in deltas:
            Product.objects.filter(pk=pid).update(stock=F('stock') - delta)
            batch_ids = invoice_batches.get(pid) or set()
            if warehouse_id and len(batch_ids) == 1:
                batch_id = next(iter(batch_ids))
                sp, _ = StockPoint.objects.get_or_create(
                    batch_id=batch_id, warehouse_id=warehouse_id, defaults={'quantity': 0}
                )
                StockPoint.objects.filter(pk=sp.pk).update(quantity=F('quantity') - delta)

        invoice.challan_stock_applied = new_applied
        invoice.is_challan_converted = True
        SalesInvoice.objects.filter(pk=invoice.pk).update(
            challan_stock_applied=new_applied,
            is_challan_converted=True,
        )
        return warnings

    @classmethod
    def revert_challan_invoice_stock(cls, invoice):
        """Reverses any net stock adjustment applied by a challan-converted SalesInvoice on deletion."""
        from inventory.models import Product, StockPoint

        if getattr(invoice, 'status', None) == 'draft':
            return
        applied_map = getattr(invoice, 'challan_stock_applied', None) or {}
        if not applied_map:
            return

        warehouse_id = getattr(invoice, 'warehouse_id', None)
        batches_by_pid = {}
        if warehouse_id:
            for item in invoice.items.all():
                if getattr(item, 'product_id', None) and getattr(item, 'batch_id', None):
                    batches_by_pid.setdefault(str(item.product_id), set()).add(str(item.batch_id))

        for pid, val_str in applied_map.items():
            try:
                applied = Decimal(str(val_str or '0'))
            except Exception:
                applied = Decimal('0')
            if applied != 0:
                Product.objects.filter(pk=pid).update(stock=F('stock') + applied)
                batch_ids = batches_by_pid.get(str(pid)) or set()
                if warehouse_id and len(batch_ids) == 1:
                    batch_id = next(iter(batch_ids))
                    sp, _ = StockPoint.objects.get_or_create(
                        batch_id=batch_id, warehouse_id=warehouse_id, defaults={'quantity': 0}
                    )
                    StockPoint.objects.filter(pk=sp.pk).update(quantity=F('quantity') + applied)

    @classmethod
    def reconcile_sales_order_dispatched_state(cls, order_or_orders, tenant=None):
        """
        Reconciles SalesOrderItem.dispatched_quantity and SalesOrder.stage against
        actual linked non-cancelled DeliveryChallans and converted SalesInvoices.
        Prevents N+1 queries by executing in constant batch queries.
        """
        from billing.models_sidecar import SalesOrder, SalesOrderItem, DeliveryChallanItem
        from billing.models import SalesInvoiceItem
        from django.db.models import Sum, Q

        if not order_or_orders:
            return

        if isinstance(order_or_orders, SalesOrder):
            orders = [order_or_orders]
        elif hasattr(order_or_orders, '__iter__'):
            orders = list(order_or_orders)
        else:
            orders = [order_or_orders]

        if not orders:
            return

        order_ids = [o.id for o in orders]
        tenant_filter = {'challan__created_by': tenant} if tenant else {}

        # 1. Aggregate dispatched quantities from DeliveryChallanItems linked to these orders
        dc_agg = DeliveryChallanItem.objects.filter(
            challan__sales_order_id__in=order_ids,
            challan__status__in=['open', 'billed', 'dispatched', 'delivered'],
            **tenant_filter
        ).exclude(challan__status='cancelled').values('source_item_id').annotate(
            total_dispatched=Sum('quantity')
        )
        dispatched_map = {str(row['source_item_id']): (row['total_dispatched'] or 0) for row in dc_agg if row['source_item_id']}

        # 2. Also check if any order was directly invoiced (without DeliveryChallan)
        order_numbers = [o.order_number for o in orders if getattr(o, 'order_number', None)]
        inv_q = Q(sales_invoice__source_sales_order_id__in=order_ids)
        if order_numbers:
            inv_q |= Q(sales_invoice__po_number__in=order_numbers)
        inv_filter = {'sales_invoice__created_by': tenant} if tenant else {}
        direct_inv_agg = SalesInvoiceItem.objects.filter(
            inv_q,
            **inv_filter
        ).values('source_item_id').annotate(
            total_invoiced=Sum('quantity')
        )
        for row in direct_inv_agg:
            s_id = str(row['source_item_id']) if row.get('source_item_id') else None
            if s_id:
                dispatched_map[s_id] = max(dispatched_map.get(s_id, 0), row['total_invoiced'] or 0)

        # 3. Fetch all items for these orders and check for discrepancies
        items_to_update = []
        so_items_by_order = {}
        all_so_items = SalesOrderItem.objects.filter(order_id__in=order_ids)

        for so_item in all_so_items:
            expected_qty = dispatched_map.get(str(so_item.id), 0)
            if (so_item.dispatched_quantity or 0) != expected_qty:
                so_item.dispatched_quantity = expected_qty
                items_to_update.append(so_item)
            so_items_by_order.setdefault(so_item.order_id, []).append(so_item)

        # Batch update mismatched items in a single query (constant query, no N+1)
        if items_to_update:
            SalesOrderItem.objects.bulk_update(items_to_update, ['dispatched_quantity'])

        # 4. Update stage for each order if needed
        orders_to_update = []
        for order in orders:
            items = so_items_by_order.get(order.id, [])
            all_fulfilled = len(items) > 0 and all(i.is_fulfilled for i in items)
            any_dispatched = any((i.dispatched_quantity or 0) > 0 for i in items)
            expected_stage = 'completed' if all_fulfilled else ('shipped' if any_dispatched else 'new')
            if order.stage != expected_stage and order.stage in ['new', 'shipped', 'completed']:
                order.stage = expected_stage
                orders_to_update.append(order)

        if orders_to_update:
            SalesOrder.objects.bulk_update(orders_to_update, ['stage'])
