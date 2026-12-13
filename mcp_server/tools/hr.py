from typing import Any, Optional
from fastmcp import FastMCP
from client import cenvora_request


def register_hr_tools(mcp: FastMCP) -> None:
    @mcp.tool(
        name="cenvora_list_employees",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_list_employees(query: Optional[str] = None, limit: int = 30) -> Any:
        """List active employees in Cenvora HRMS."""
        return await cenvora_request(
            tool_name="cenvora_list_employees",
            required_scope="hr:read",
            method="GET",
            path="/api/hr/employees/",
            params={"search": query, "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_get_attendance_summary",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_attendance_summary(month: Optional[int] = None, year: Optional[int] = None) -> Any:
        """Get monthly attendance summary across employees."""
        return await cenvora_request(
            tool_name="cenvora_get_attendance_summary",
            required_scope="hr:read",
            method="GET",
            path="/api/hr/attendance/",
            params={"month": month, "year": year},
        )

    @mcp.tool(
        name="cenvora_get_payroll_status",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_payroll_status(month: Optional[int] = None, year: Optional[int] = None) -> Any:
        """Check status of monthly payroll runs and statutory deduction flags."""
        return await cenvora_request(
            tool_name="cenvora_get_payroll_status",
            required_scope="hr:read",
            method="GET",
            path="/api/hr/payroll-runs/",
            params={"month": month, "year": year},
        )
