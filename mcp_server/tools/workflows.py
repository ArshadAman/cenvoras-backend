import asyncio
from typing import Any, Literal, Optional

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from client import (
    cenvora_request,
    create_confirmation_preview,
    verify_confirmation_token,
)
from config import CENVORA_PUBLIC_URL
from resolvers import resolve_customer, resolve_invoice, resolve_product, resolve_vendor


def register_workflow_tools(mcp: FastMCP) -> None:
    @mcp.tool(
        name="cenvora_daily_owner_brief",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_daily_owner_brief() -> Any:
        """
        One-call morning brief for the business owner. Fetches dashboard KPIs,
        overdue bills, low-stock alerts, and pending CRM follow-ups in parallel.
        Gracefully returns partial results with warnings[] if any sub-endpoint times out.
        """
        tasks = {
            "snapshot": cenvora_request(
                tool_name="cenvora_daily_owner_brief.snapshot",
                required_scope="analytics:read",
                method="GET",
                path="/api/analytics/dashboard/",
            ),
            "overdue_bills": cenvora_request(
                tool_name="cenvora_daily_owner_brief.overdue",
                required_scope="billing:read",
                method="GET",
                path="/api/billing/reports/overdue-bills/",
            ),
            "low_stock": cenvora_request(
                tool_name="cenvora_daily_owner_brief.low_stock",
                required_scope="inventory:read",
                method="GET",
                path="/api/inventory/products/",
                params={"low_stock": "true", "page_size": 10},
            ),
            "followups": cenvora_request(
                tool_name="cenvora_daily_owner_brief.followups",
                required_scope="crm:read",
                method="GET",
                path="/api/crm/tasks/",
                params={"status": "pending", "page_size": 10},
            ),
        }
        keys = list(tasks.keys())
        outcomes = await asyncio.gather(*tasks.values(), return_exceptions=True)

        brief: dict[str, Any] = {}
        warnings: list[str] = []
        for k, res in zip(keys, outcomes):
            if isinstance(res, Exception):
                brief[k] = None
                warnings.append(f"{k}: {str(res)}")
            else:
                brief[k] = res
        brief["warnings"] = warnings
        return brief

    @mcp.tool(
        name="cenvora_quick_bill",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_quick_bill(
        customer: str,
        line_items: list[dict[str, Any]],
        mode: Literal["draft", "final"] = "draft",
        invoice_date: Optional[str] = None,
        due_date: Optional[str] = None,
        notes: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """
        Owner-friendly bill builder using names/phones (no UUIDs needed).
        Each line_item takes: {"product": "<name or SKU>", "quantity": 2, "rate": optional override}.
        Defaults to mode='draft'; pass mode='final' when the user explicitly asks for a final bill.
        Returns invoice details + direct PDF download URL.
        """
        cust_obj = await resolve_customer(customer)
        resolved_items = []
        for li in line_items:
            prod_query = str(li.get("product") or li.get("name") or "").strip()
            if not prod_query:
                raise ToolError("Each line_item requires a 'product' name or SKU.")
            prod = await resolve_product(prod_query)
            qty = li.get("quantity", 1)
            rate = li.get("rate", prod.get("sale_price") or prod.get("price") or 0)
            resolved_items.append(
                {
                    "product": prod["id"],
                    "quantity": qty,
                    "price": rate,
                    "tax": prod.get("gst_rate") or prod.get("tax") or 0,
                    "hsn_sac_code": prod.get("hsn_sac_code") or "",
                }
            )

        payload = {
            "customer": cust_obj["id"],
            "items": resolved_items,
            "status": "final" if mode == "final" else "draft",
            "invoice_date": invoice_date,
            "due_date": due_date,
            "notes": notes or "",
        }
        created = await cenvora_request(
            tool_name="cenvora_quick_bill",
            required_scope="billing:write",
            method="POST",
            path="/api/billing/sales-invoices/",
            payload={k: v for k, v in payload.items() if v is not None},
            idempotency_key=idempotency_key,
        )
        inv_id = created.get("id") if isinstance(created, dict) else None
        if inv_id:
            created["pdf_url"] = f"{CENVORA_PUBLIC_URL}/api/billing/sales-invoices/{inv_id}/pdf/"
        return created

    @mcp.tool(
        name="cenvora_collect_payment",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_collect_payment(
        customer: str,
        amount: float,
        payment_mode: Literal["cash", "upi", "bank_transfer", "cheque", "card"] = "upi",
        invoice_number: Optional[str] = None,
        reference: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """Record a customer payment by customer name/phone (and optional invoice number)."""
        cust_obj = await resolve_customer(customer)
        payload: dict[str, Any] = {
            "customer": cust_obj["id"],
            "amount": amount,
            "payment_mode": payment_mode,
            "reference": reference or "",
        }
        if invoice_number:
            inv = await resolve_invoice(invoice_number)
            payload["invoice"] = inv["id"]
        return await cenvora_request(
            tool_name="cenvora_collect_payment",
            required_scope="billing:write",
            method="POST",
            path="/api/billing/payments/",
            payload=payload,
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_purchase_entry",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_purchase_entry(
        vendor: str,
        line_items: list[dict[str, Any]],
        bill_number: Optional[str] = None,
        bill_date: Optional[str] = None,
        notes: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """Record a vendor purchase bill using vendor and product names (no UUIDs needed)."""
        vend_obj = await resolve_vendor(vendor)
        resolved_items = []
        for li in line_items:
            prod = await resolve_product(str(li.get("product") or li.get("name") or ""))
            resolved_items.append(
                {
                    "product": prod["id"],
                    "quantity": li.get("quantity", 1),
                    "price": li.get("rate", prod.get("price") or 0),
                    "tax": prod.get("gst_rate") or prod.get("tax") or 0,
                }
            )
        payload = {
            "vendor": vend_obj["id"],
            "bill_number": bill_number,
            "bill_date": bill_date,
            "items": resolved_items,
            "notes": notes or "",
        }
        return await cenvora_request(
            tool_name="cenvora_purchase_entry",
            required_scope="billing:write",
            method="POST",
            path="/api/billing/purchase-bills/",
            payload={k: v for k, v in payload.items() if v is not None},
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_send_invoice_message",
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    )
    async def cenvora_send_invoice_message(
        invoice_number: str,
        channel: Literal["whatsapp", "email"] = "whatsapp",
        custom_message: str = "",
        confirm: bool = False,
        confirmation_token: str = "",
    ) -> Any:
        """
        Send an invoice to a real customer via WhatsApp or Email.
        SAFETY GATE: Always call with confirm=false first to get a 2-line preview and
        confirmation_token. Only execute with confirm=true after explicit user approval.
        """
        inv = await resolve_invoice(invoice_number)
        payload = {
            "invoice_id": inv["id"],
            "channel": channel,
            "message": custom_message,
        }
        if not confirm:
            return await create_confirmation_preview(
                "cenvora_send_invoice_message",
                payload,
                f"Send invoice {inv.get('invoice_number')} (₹{inv.get('total_amount', '')}) to "
                f"{inv.get('customer_name', 'customer')} via {channel.upper()}.",
            )
        await verify_confirmation_token("cenvora_send_invoice_message", payload, confirmation_token)
        return await cenvora_request(
            tool_name="cenvora_send_invoice_message",
            required_scope="billing:write",
            method="POST",
            path="/api/integration/notifications/send/",
            payload=payload,
        )

    @mcp.tool(
        name="cenvora_send_payment_reminders",
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    )
    async def cenvora_send_payment_reminders(
        channel: Literal["whatsapp", "email"] = "whatsapp",
        min_overdue_days: int = 1,
        confirm: bool = False,
        confirmation_token: str = "",
    ) -> Any:
        """
        Send payment reminders to overdue customers.
        SAFETY GATE: Always call with confirm=false first for a recipient preview and confirmation_token.
        """
        payload = {"channel": channel, "min_overdue_days": min_overdue_days}
        if not confirm:
            overdue = await cenvora_request(
                tool_name="cenvora_send_payment_reminders.preview",
                required_scope="billing:read",
                method="GET",
                path="/api/billing/reports/overdue-bills/",
            )
            count = len(overdue) if isinstance(overdue, list) else len(overdue.get("results", overdue.get("bills", []))) if isinstance(overdue, dict) else 0
            return await create_confirmation_preview(
                "cenvora_send_payment_reminders",
                payload,
                f"Send payment reminders via {channel.upper()} to overdue customers ({count} bill(s) >= {min_overdue_days} day(s) overdue).",
            )
        await verify_confirmation_token("cenvora_send_payment_reminders", payload, confirmation_token)
        return await cenvora_request(
            tool_name="cenvora_send_payment_reminders",
            required_scope="billing:write",
            method="POST",
            path="/api/integration/notifications/send-reminders/",
            payload=payload,
        )
