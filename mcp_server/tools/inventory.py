from typing import Any, Optional
from fastmcp import FastMCP
from client import cenvora_request


def register_inventory_tools(mcp: FastMCP) -> None:
    @mcp.tool(
        name="cenvora_search_products",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_search_products(query: Optional[str] = None, limit: int = 25) -> Any:
        """Search inventory products by name, SKU, barcode, or HSN code."""
        return await cenvora_request(
            tool_name="cenvora_search_products",
            required_scope="inventory:read",
            method="GET",
            path="/api/inventory/products/",
            params={"search": query, "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_get_stock_levels",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_stock_levels(product_id: str) -> Any:
        """Get current stock quantity and batch/warehouse details for a product."""
        return await cenvora_request(
            tool_name="cenvora_get_stock_levels",
            required_scope="inventory:read",
            method="GET",
            path=f"/api/inventory/products/{product_id}/",
        )

    @mcp.tool(
        name="cenvora_low_stock_alerts",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_low_stock_alerts(limit: int = 30) -> Any:
        """List products currently below reorder threshold or out of stock."""
        return await cenvora_request(
            tool_name="cenvora_low_stock_alerts",
            required_scope="inventory:read",
            method="GET",
            path="/api/inventory/products/",
            params={"low_stock": "true", "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_create_product",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_create_product(
        name: str,
        sale_price: float,
        purchase_price: Optional[float] = None,
        hsn_sac_code: Optional[str] = None,
        gst_rate: Optional[float] = None,
        unit: str = "pcs",
        opening_stock: float = 0,
        idempotency_key: str = "",
    ) -> Any:
        """Create a new product/SKU in Cenvora inventory."""
        payload = {
            "name": name,
            "sale_price": sale_price,
            "price": purchase_price if purchase_price is not None else sale_price,
            "hsn_sac_code": hsn_sac_code or "",
            "gst_rate": gst_rate if gst_rate is not None else 18,
            "unit": unit,
            "stock": opening_stock,
        }
        return await cenvora_request(
            tool_name="cenvora_create_product",
            required_scope="inventory:write",
            method="POST",
            path="/api/inventory/products/",
            payload=payload,
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_adjust_stock",
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_adjust_stock(
        product_id: str,
        quantity_delta: float,
        reason: str,
        idempotency_key: str = "",
    ) -> Any:
        """Adjust stock up or down for a product (requires reason for audit trail)."""
        return await cenvora_request(
            tool_name="cenvora_adjust_stock",
            required_scope="inventory:write",
            method="POST",
            path="/api/inventory/stock-adjustments/",
            payload={"product": product_id, "quantity": quantity_delta, "reason": reason},
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_list_warehouses",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_list_warehouses() -> Any:
        """List all warehouses / godowns / stock points."""
        return await cenvora_request(
            tool_name="cenvora_list_warehouses",
            required_scope="inventory:read",
            method="GET",
            path="/api/inventory/stock-points/",
        )

    @mcp.tool(
        name="cenvora_get_expiry_summary",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_expiry_summary(days: int = 30) -> Any:
        """List inventory batches expiring within the next N days (default 30)."""
        return await cenvora_request(
            tool_name="cenvora_get_expiry_summary",
            required_scope="inventory:read",
            method="GET",
            path="/api/inventory/reports/expiry-summary/",
            params={"days": days},
        )

    @mcp.tool(
        name="cenvora_lookup_barcode",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_lookup_barcode(barcode: str) -> Any:
        """Look up a product by barcode."""
        return await cenvora_request(
            tool_name="cenvora_lookup_barcode",
            required_scope="inventory:read",
            method="GET",
            path=f"/api/integration/barcode/{barcode}/",
        )
