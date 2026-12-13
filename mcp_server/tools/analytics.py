from typing import Any, Optional
from fastmcp import FastMCP
from client import cenvora_request


def register_analytics_tools(mcp: FastMCP) -> None:
    @mcp.tool(
        name="cenvora_get_business_snapshot",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_business_snapshot() -> Any:
        """Get top-level business KPIs: revenue, pending receivables, payables, and sales trends."""
        return await cenvora_request(
            tool_name="cenvora_get_business_snapshot",
            required_scope="analytics:read",
            method="GET",
            path="/api/analytics/dashboard/",
        )

    @mcp.tool(
        name="cenvora_get_receivables_aging",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_receivables_aging() -> Any:
        """Get customer receivables aging buckets (0-30, 31-60, 61-90, 90+ days overdue)."""
        return await cenvora_request(
            tool_name="cenvora_get_receivables_aging",
            required_scope="analytics:read",
            method="GET",
            path="/api/analytics/receivables-aging/",
        )

    @mcp.tool(
        name="cenvora_get_item_profitability",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_item_profitability(date_from: Optional[str] = None, date_to: Optional[str] = None) -> Any:
        """Get item-wise gross profit, COGS, and margin percentage."""
        return await cenvora_request(
            tool_name="cenvora_get_item_profitability",
            required_scope="analytics:read",
            method="GET",
            path="/api/analytics/item-profitability/",
            params={"date_from": date_from, "date_to": date_to},
        )

    @mcp.tool(
        name="cenvora_export_report_link",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_export_report_link(
        report_type: str,
        fmt: str = "csv",
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
    ) -> Any:
        """Generate metadata or export payload for a report (sales, gst, trial_balance, stock)."""
        return await cenvora_request(
            tool_name="cenvora_export_report_link",
            required_scope="reports:read",
            method="GET",
            path=f"/api/reports/{report_type}/",
            params={"format": fmt, "date_from": date_from, "date_to": date_to},
        )
