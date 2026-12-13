from typing import Any, Literal, Optional
from fastmcp import FastMCP
from client import cenvora_request
from config import CENVORA_PUBLIC_URL
from resolvers import resolve_customer, resolve_invoice, resolve_vendor


def register_party_tools(mcp: FastMCP) -> None:
    @mcp.tool(
        name="cenvora_search_customers",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_search_customers(query: Optional[str] = None, limit: int = 20) -> Any:
        """Search customers by name, phone, email, or GSTIN."""
        return await cenvora_request(
            tool_name="cenvora_search_customers",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/customers/",
            params={"search": query, "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_create_customer",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_create_customer(
        name: str,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        gstin: Optional[str] = None,
        address: Optional[str] = None,
        state: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """Create a new customer profile in Cenvora."""
        payload = {
            "name": name,
            "phone": phone or "",
            "email": email or "",
            "gstin": gstin or "",
            "address": address or "",
            "state": state or "",
        }
        return await cenvora_request(
            tool_name="cenvora_create_customer",
            required_scope="billing:write",
            method="POST",
            path="/api/billing/customers/",
            payload=payload,
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_search_vendors",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_search_vendors(query: Optional[str] = None, limit: int = 20) -> Any:
        """Search vendors/suppliers by name, phone, or GSTIN."""
        return await cenvora_request(
            tool_name="cenvora_search_vendors",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/vendors/",
            params={"search": query, "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_create_vendor",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_create_vendor(
        name: str,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        gstin: Optional[str] = None,
        address: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """Create a new vendor/supplier in Cenvora."""
        return await cenvora_request(
            tool_name="cenvora_create_vendor",
            required_scope="billing:write",
            method="POST",
            path="/api/billing/vendors/",
            payload={"name": name, "phone": phone or "", "email": email or "", "gstin": gstin or "", "address": address or ""},
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_list_purchase_bills",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_list_purchase_bills(query: Optional[str] = None, limit: int = 20) -> Any:
        """List vendor purchase bills."""
        return await cenvora_request(
            tool_name="cenvora_list_purchase_bills",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/purchase-bills/",
            params={"search": query, "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_list_unpaid_vendor_bills",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_list_unpaid_vendor_bills(vendor: Optional[str] = None) -> Any:
        """List unpaid vendor purchase bills (filter optionally by vendor name)."""
        params: dict[str, Any] = {}
        if vendor:
            v = await resolve_vendor(vendor)
            params["vendor"] = v["id"]
        return await cenvora_request(
            tool_name="cenvora_list_unpaid_vendor_bills",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/vendor-payments/unpaid-bills/",
            params=params,
        )

    @mcp.tool(
        name="cenvora_record_vendor_payment",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_record_vendor_payment(
        vendor: str,
        amount: float,
        payment_mode: Literal["cash", "upi", "bank_transfer", "cheque"] = "bank_transfer",
        reference: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """Record a payment made to a vendor by name/phone."""
        v = await resolve_vendor(vendor)
        return await cenvora_request(
            tool_name="cenvora_record_vendor_payment",
            required_scope="billing:write",
            method="POST",
            path="/api/billing/vendor-payments/",
            payload={"vendor": v["id"], "amount": amount, "payment_mode": payment_mode, "reference": reference or ""},
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_get_invoice_pdf_url",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_invoice_pdf_url(invoice_number: str) -> Any:
        """Get the direct PDF download URL for a sales invoice by invoice number."""
        inv = await resolve_invoice(invoice_number)
        return {
            "invoice_id": inv["id"],
            "invoice_number": inv.get("invoice_number"),
            "customer_name": inv.get("customer_name"),
            "total_amount": inv.get("total_amount"),
            "pdf_url": f"{CENVORA_PUBLIC_URL}/api/billing/sales-invoices/{inv['id']}/pdf/",
        }

    @mcp.tool(
        name="cenvora_get_party_statement",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_party_statement(
        party_name: str,
        party_type: Literal["customer", "vendor"] = "customer",
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
    ) -> Any:
        """Fetch chronological statement of account for a customer or vendor by name."""
        party = await (resolve_customer(party_name) if party_type == "customer" else resolve_vendor(party_name))
        return await cenvora_request(
            tool_name="cenvora_get_party_statement",
            required_scope="ledger:read",
            method="GET",
            path="/api/ledger/partner-statement/",
            params={"party_id": party["id"], "party_type": party_type, "date_from": date_from, "date_to": date_to},
        )
