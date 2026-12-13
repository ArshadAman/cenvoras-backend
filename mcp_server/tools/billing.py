from typing import Any, Literal, Optional
from fastmcp import FastMCP
from client import cenvora_request


def register_billing_tools(mcp: FastMCP) -> None:
    @mcp.tool(
        name="cenvora_search_invoices",
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def cenvora_search_invoices(
        query: Optional[str] = None,
        status: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: int = 20,
    ) -> Any:
        """Search sales invoices by customer name, invoice number, status, or date range (YYYY-MM-DD)."""
        return await cenvora_request(
            tool_name="cenvora_search_invoices",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/sales-invoices/",
            params={"search": query, "status": status, "date_from": date_from, "date_to": date_to, "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_get_invoice",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_invoice(invoice_id: str) -> Any:
        """Fetch full details of a specific sales invoice by ID."""
        return await cenvora_request(
            tool_name="cenvora_get_invoice",
            required_scope="billing:read",
            method="GET",
            path=f"/api/billing/sales-invoices/{invoice_id}/",
        )

    @mcp.tool(
        name="cenvora_create_gst_invoice",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_create_gst_invoice(
        customer_id: str,
        items: list[dict[str, Any]],
        mode: Literal["draft", "final"] = "draft",
        invoice_date: Optional[str] = None,
        due_date: Optional[str] = None,
        notes: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """
        Create a GST sales invoice. Defaults to mode='draft' when intent is ambiguous.
        Pass mode='final' when the user explicitly asks to create a final bill/invoice.
        Each item should include product/description, quantity, rate, and optional gst_rate/hsn_code.
        """
        payload = {
            "customer": customer_id,
            "items": items,
            "status": "final" if mode == "final" else "draft",
            "invoice_date": invoice_date,
            "due_date": due_date,
            "notes": notes or "",
        }
        return await cenvora_request(
            tool_name="cenvora_create_gst_invoice",
            required_scope="billing:write",
            method="POST",
            path="/api/billing/sales-invoices/",
            payload={k: v for k, v in payload.items() if v is not None},
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_finalize_invoice",
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_finalize_invoice(invoice_id: str, idempotency_key: str = "") -> Any:
        """Finalize a draft sales invoice so it posts to the ledger and becomes immutable."""
        return await cenvora_request(
            tool_name="cenvora_finalize_invoice",
            required_scope="billing:write",
            method="PATCH",
            path=f"/api/billing/sales-invoices/{invoice_id}/edit/",
            payload={"status": "final"},
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_create_quotation",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_create_quotation(
        customer_id: str,
        items: list[dict[str, Any]],
        valid_until: Optional[str] = None,
        notes: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """Create a sales quotation / estimate for a customer."""
        payload = {"customer": customer_id, "items": items, "valid_until": valid_until, "notes": notes or ""}
        return await cenvora_request(
            tool_name="cenvora_create_quotation",
            required_scope="billing:write",
            method="POST",
            path="/api/billing/quotations/",
            payload={k: v for k, v in payload.items() if v is not None},
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_record_payment",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_record_payment(
        invoice_id: str,
        amount: float,
        payment_mode: Literal["cash", "upi", "bank_transfer", "cheque", "card"] = "bank_transfer",
        payment_date: Optional[str] = None,
        reference: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """Record a customer payment receipt against a sales invoice."""
        payload = {
            "invoice": invoice_id,
            "amount": amount,
            "payment_mode": payment_mode,
            "payment_date": payment_date,
            "reference": reference or "",
        }
        return await cenvora_request(
            tool_name="cenvora_record_payment",
            required_scope="billing:write",
            method="POST",
            path="/api/billing/payments/",
            payload={k: v for k, v in payload.items() if v is not None},
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_get_gst_summary",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_gst_summary(month: Optional[int] = None, year: Optional[int] = None) -> Any:
        """Get GSTR-1 / GSTR-3B tax summary (CGST, SGST, IGST, ITC) for a month/year."""
        return await cenvora_request(
            tool_name="cenvora_get_gst_summary",
            required_scope="billing:read",
            method="GET",
            path="/api/analytics/gst-summary/",
            params={"month": month, "year": year},
        )
