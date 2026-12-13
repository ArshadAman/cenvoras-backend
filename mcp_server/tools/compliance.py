from typing import Any, Optional
from fastmcp import FastMCP
from client import (
    cenvora_request,
    create_confirmation_preview,
    verify_confirmation_token,
)
from resolvers import resolve_invoice


def register_compliance_tools(mcp: FastMCP) -> None:
    @mcp.tool(
        name="cenvora_get_hsn_summary",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_hsn_summary(month: Optional[int] = None, year: Optional[int] = None) -> Any:
        """Get HSN/SAC-wise GST summary for GSTR-1 filing."""
        return await cenvora_request(
            tool_name="cenvora_get_hsn_summary",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/gst/hsn-summary/",
            params={"month": month, "year": year},
        )

    @mcp.tool(
        name="cenvora_get_gstr1_status",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_gstr1_status(month: Optional[int] = None, year: Optional[int] = None) -> Any:
        """Check GSTR-1 filing readiness and status."""
        return await cenvora_request(
            tool_name="cenvora_get_gstr1_status",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/gst/gstr1-filing/",
            params={"month": month, "year": year},
        )

    @mcp.tool(
        name="cenvora_export_gstr1_json",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_export_gstr1_json(month: Optional[int] = None, year: Optional[int] = None) -> Any:
        """Export GSTR-1 JSON payload for GST portal upload."""
        return await cenvora_request(
            tool_name="cenvora_export_gstr1_json",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/gst/gstr1-export/",
            params={"month": month, "year": year},
        )

    @mcp.tool(
        name="cenvora_get_gstr3b",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_gstr3b(month: Optional[int] = None, year: Optional[int] = None) -> Any:
        """Get GSTR-3B return summary (output tax, ITC, net liability)."""
        return await cenvora_request(
            tool_name="cenvora_get_gstr3b",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/gst/gstr3b/",
            params={"month": month, "year": year},
        )

    @mcp.tool(
        name="cenvora_get_rcm_check",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_rcm_check() -> Any:
        """Compare Reverse Charge Mechanism (RCM) ledger vs GSTR-3B."""
        return await cenvora_request(
            tool_name="cenvora_get_rcm_check",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/gst/rcm-ledger-vs-3b/",
        )

    @mcp.tool(
        name="cenvora_get_rule37_itc_alerts",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_rule37_itc_alerts() -> Any:
        """List vendor bills approaching the 180-day Rule 37 ITC reversal deadline."""
        return await cenvora_request(
            tool_name="cenvora_get_rule37_itc_alerts",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/rule37-itc/",
        )

    @mcp.tool(
        name="cenvora_generate_einvoice",
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
    )
    async def cenvora_generate_einvoice(
        invoice_number: str,
        confirm: bool = False,
        confirmation_token: str = "",
    ) -> Any:
        """
        Generate statutory GST e-Invoice (IRN) for a finalized invoice.
        SAFETY GATE: Call with confirm=false first for preview + confirmation_token.
        """
        inv = await resolve_invoice(invoice_number)
        payload = {"invoice_id": inv["id"]}
        if not confirm:
            return await create_confirmation_preview(
                "cenvora_generate_einvoice",
                payload,
                f"Generate statutory GST e-Invoice (IRN) for {inv.get('invoice_number')} (₹{inv.get('total_amount', '')}).",
            )
        await verify_confirmation_token("cenvora_generate_einvoice", payload, confirmation_token)
        return await cenvora_request(
            tool_name="cenvora_generate_einvoice",
            required_scope="billing:write",
            method="POST",
            path="/api/billing/gst/e-invoice/",
            payload=payload,
        )

    @mcp.tool(
        name="cenvora_generate_eway_bill",
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
    )
    async def cenvora_generate_eway_bill(
        invoice_number: str,
        vehicle_number: Optional[str] = None,
        distance_km: Optional[int] = None,
        confirm: bool = False,
        confirmation_token: str = "",
    ) -> Any:
        """
        Generate statutory GST e-Way Bill for goods transport.
        SAFETY GATE: Call with confirm=false first for preview + confirmation_token.
        """
        inv = await resolve_invoice(invoice_number)
        payload = {
            "invoice_id": inv["id"],
            "vehicle_number": vehicle_number or "",
            "distance_km": distance_km or 0,
        }
        if not confirm:
            return await create_confirmation_preview(
                "cenvora_generate_eway_bill",
                payload,
                f"Generate e-Way Bill for invoice {inv.get('invoice_number')} (vehicle: {vehicle_number or 'N/A'}, distance: {distance_km or 0} km).",
            )
        await verify_confirmation_token("cenvora_generate_eway_bill", payload, confirmation_token)
        return await cenvora_request(
            tool_name="cenvora_generate_eway_bill",
            required_scope="billing:write",
            method="POST",
            path="/api/billing/gst/e-way-bill/",
            payload=payload,
        )

    @mcp.tool(
        name="cenvora_get_balance_sheet",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_balance_sheet(as_of_date: Optional[str] = None) -> Any:
        """Get Cenvora Balance Sheet (assets, liabilities, equity)."""
        return await cenvora_request(
            tool_name="cenvora_get_balance_sheet",
            required_scope="ledger:read",
            method="GET",
            path="/api/ledger/balance-sheet/",
            params={"date": as_of_date},
        )

    @mcp.tool(
        name="cenvora_get_cashbook",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_cashbook(date_from: Optional[str] = None, date_to: Optional[str] = None) -> Any:
        """Get chronological Cashbook report."""
        return await cenvora_request(
            tool_name="cenvora_get_cashbook",
            required_scope="ledger:read",
            method="GET",
            path="/api/ledger/cashbook/",
            params={"date_from": date_from, "date_to": date_to},
        )

    @mcp.tool(
        name="cenvora_record_bank_deposit",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_record_bank_deposit(
        amount: float,
        description: str = "Cash deposit to bank",
        deposit_date: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """Record a cash-to-bank deposit journal entry."""
        payload = {"amount": amount, "description": description, "date": deposit_date}
        return await cenvora_request(
            tool_name="cenvora_record_bank_deposit",
            required_scope="ledger:write",
            method="POST",
            path="/api/ledger/bank-deposit/",
            payload={k: v for k, v in payload.items() if v is not None},
            idempotency_key=idempotency_key,
        )
