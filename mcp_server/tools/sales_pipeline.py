from typing import Any, Optional
from fastmcp import FastMCP
from client import cenvora_request
from resolvers import resolve_customer


def register_sales_pipeline_tools(mcp: FastMCP) -> None:
    # Quotations
    @mcp.tool(
        name="cenvora_list_quotations",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_list_quotations(query: Optional[str] = None, limit: int = 20) -> Any:
        """List sales quotations / estimates."""
        return await cenvora_request(
            tool_name="cenvora_list_quotations",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/quotations/",
            params={"search": query, "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_convert_quote_to_order",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_convert_quote_to_order(quotation_id: str, idempotency_key: str = "") -> Any:
        """Convert an accepted quotation into a Sales Order."""
        return await cenvora_request(
            tool_name="cenvora_convert_quote_to_order",
            required_scope="billing:write",
            method="POST",
            path=f"/api/billing/quotations/{quotation_id}/convert-to-sales-order/",
            idempotency_key=idempotency_key,
        )

    # Sales Orders
    @mcp.tool(
        name="cenvora_list_sales_orders",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_list_sales_orders(query: Optional[str] = None, status: Optional[str] = None, limit: int = 20) -> Any:
        """List sales orders."""
        return await cenvora_request(
            tool_name="cenvora_list_sales_orders",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/sales-orders/",
            params={"search": query, "status": status, "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_create_sales_order",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_create_sales_order(
        customer: str,
        items: list[dict[str, Any]],
        notes: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """Create a sales order using customer name/phone."""
        cust = await resolve_customer(customer)
        return await cenvora_request(
            tool_name="cenvora_create_sales_order",
            required_scope="billing:write",
            method="POST",
            path="/api/billing/sales-orders/",
            payload={"customer": cust["id"], "items": items, "notes": notes or ""},
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_convert_order_to_invoice",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_convert_order_to_invoice(order_id: str, idempotency_key: str = "") -> Any:
        """Convert a Sales Order directly into a Sales Invoice."""
        return await cenvora_request(
            tool_name="cenvora_convert_order_to_invoice",
            required_scope="billing:write",
            method="POST",
            path=f"/api/billing/sales-orders/{order_id}/convert-to-invoice/",
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_convert_order_to_challan",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_convert_order_to_challan(order_id: str, idempotency_key: str = "") -> Any:
        """Convert a Sales Order into a Delivery Challan for dispatch."""
        return await cenvora_request(
            tool_name="cenvora_convert_order_to_challan",
            required_scope="billing:write",
            method="POST",
            path=f"/api/billing/sales-orders/{order_id}/convert-to-challan/",
            idempotency_key=idempotency_key,
        )

    # Delivery Challans
    @mcp.tool(
        name="cenvora_list_delivery_challans",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_list_delivery_challans(query: Optional[str] = None, limit: int = 20) -> Any:
        """List delivery challans."""
        return await cenvora_request(
            tool_name="cenvora_list_delivery_challans",
            required_scope="billing:read",
            method="GET",
            path="/api/billing/delivery-challans/",
            params={"search": query, "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_convert_challan_to_invoice",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_convert_challan_to_invoice(challan_id: str, idempotency_key: str = "") -> Any:
        """Convert a Delivery Challan into a Tax Invoice."""
        return await cenvora_request(
            tool_name="cenvora_convert_challan_to_invoice",
            required_scope="billing:write",
            method="POST",
            path=f"/api/billing/delivery-challans/{challan_id}/convert-to-invoice/",
            idempotency_key=idempotency_key,
        )

    # CRM B2B Pipeline
    @mcp.tool(
        name="cenvora_search_crm_accounts",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_search_crm_accounts(query: Optional[str] = None, limit: int = 20) -> Any:
        """Search B2B CRM accounts."""
        return await cenvora_request(
            tool_name="cenvora_search_crm_accounts",
            required_scope="crm:read",
            method="GET",
            path="/api/crm/accounts/",
            params={"search": query, "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_search_crm_deals",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_search_crm_deals(query: Optional[str] = None, stage: Optional[str] = None, limit: int = 20) -> Any:
        """Search CRM pipeline deals."""
        return await cenvora_request(
            tool_name="cenvora_search_crm_deals",
            required_scope="crm:read",
            method="GET",
            path="/api/crm/deals/",
            params={"search": query, "stage": stage, "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_create_crm_deal",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_create_crm_deal(
        title: str,
        value: float,
        account_id: Optional[str] = None,
        stage: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """Create a new B2B deal in CRM pipeline."""
        payload = {"title": title, "value": value, "account": account_id, "stage": stage}
        return await cenvora_request(
            tool_name="cenvora_create_crm_deal",
            required_scope="crm:write",
            method="POST",
            path="/api/crm/deals/",
            payload={k: v for k, v in payload.items() if v is not None},
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_get_crm_forecast",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_crm_forecast() -> Any:
        """Get CRM revenue forecast and pipeline metrics."""
        return await cenvora_request(
            tool_name="cenvora_get_crm_forecast",
            required_scope="crm:read",
            method="GET",
            path="/api/crm/analytics/forecast/",
        )

    @mcp.tool(
        name="cenvora_get_crm_leaderboard",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_crm_leaderboard() -> Any:
        """Get sales rep performance leaderboard from CRM."""
        return await cenvora_request(
            tool_name="cenvora_get_crm_leaderboard",
            required_scope="crm:read",
            method="GET",
            path="/api/crm/analytics/leaderboard/",
        )
