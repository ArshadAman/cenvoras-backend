from contextlib import asynccontextmanager
import json
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
import uvicorn
from fastmcp import FastMCP

from client import (
    cenvora_request,
    current_bearer_token,
    current_token_info,
    introspect_token,
    start_client_resources,
    stop_client_resources,
)
from config import MCP_HOST, MCP_PORT, PROTECTED_RESOURCE_METADATA_URL
from tools.analytics import register_analytics_tools
from tools.billing import register_billing_tools
from tools.compliance import register_compliance_tools
from tools.crm import register_crm_tools
from tools.hr import register_hr_tools
from tools.inventory import register_inventory_tools
from tools.ledger import register_ledger_tools
from tools.parties import register_party_tools
from tools.sales_pipeline import register_sales_pipeline_tools
from tools.workflows import register_workflow_tools

mcp = FastMCP(
    name="Cenvora ERP",
    instructions=(
        "You are connected to Cenvora, an Indian SME ERP and GST accounting platform. "
        "Prefer the high-level owner workflow tools first (cenvora_daily_owner_brief, cenvora_quick_bill, "
        "cenvora_collect_payment, cenvora_purchase_entry) so users can speak in names/phones rather than UUIDs. "
        "For invoice creation, default to mode='draft' unless the user explicitly asks for a final bill "
        "(mode='final'). For external customer messages and statutory govt filings (WhatsApp/Email, "
        "e-Invoice IRN, e-Way Bill), ALWAYS call with confirm=false first, show the preview to the user, "
        "and only re-call with confirm=true and the returned confirmation_token after explicit approval."
    ),
)

# Register owner-centric workflows + full ERP parity & sales pipeline tools
register_workflow_tools(mcp)
register_party_tools(mcp)
register_sales_pipeline_tools(mcp)
register_compliance_tools(mcp)
register_billing_tools(mcp)
register_crm_tools(mcp)
register_inventory_tools(mcp)
register_ledger_tools(mcp)
register_analytics_tools(mcp)
register_hr_tools(mcp)


# =============================================================================
# Read-Only MCP Resources
# =============================================================================

@mcp.resource("cenvora://business/profile")
async def resource_business_profile() -> str:
    data = await cenvora_request(
        tool_name="resource_business_profile",
        required_scope="analytics:read",
        method="GET",
        path="/api/users/profile/",
    )
    return json.dumps(data, default=str)


@mcp.resource("cenvora://compliance/calendar")
async def resource_compliance_calendar() -> str:
    calendar = {
        "GSTR-1": "11th of every following month",
        "GSTR-3B": "20th of every following month",
        "TDS Deposit": "7th of every following month",
        "Advance Tax": "Jun 15 (15%), Sep 15 (45%), Dec 15 (75%), Mar 15 (100%)",
        "MSME 43B(h)": "Pay Udyam MSME vendors within 45 days (15 days if no agreement)",
    }
    return json.dumps(calendar)


@mcp.resource("cenvora://coa/summary")
async def resource_coa_summary() -> str:
    data = await cenvora_request(
        tool_name="resource_coa_summary",
        required_scope="ledger:read",
        method="GET",
        path="/api/ledger/accounts/",
    )
    return json.dumps(data, default=str)


# =============================================================================
# Reusable MCP Prompt Templates
# =============================================================================

@mcp.prompt("daily_business_brief")
def prompt_daily_business_brief() -> str:
    return (
        "Fetch cenvora_get_business_snapshot, cenvora_low_stock_alerts, and cenvora_list_followups. "
        "Summarize revenue, pending receivables, low stock items, and today's urgent CRM follow-ups "
        "in 5 concise bullet points."
    )


@mcp.prompt("monthly_gst_check")
def prompt_monthly_gst_check(month: int = 0, year: int = 0) -> str:
    period = f"for {month}/{year}" if month and year else "for the current period"
    return (
        f"Call cenvora_get_gst_summary {period} and cenvora_get_trial_balance. "
        "Report output GST, input tax credit, net payable, and flag any anomalies."
    )


@mcp.prompt("overdue_receivables_followup")
def prompt_overdue_receivables_followup() -> str:
    return (
        "Call cenvora_get_receivables_aging and list customers overdue by more than 30 days. "
        "Draft polite payment reminder messages for the top 3 overdue accounts."
    )


# =============================================================================
# RFC 9728 Auth Middleware & Starlette ASGI App
# =============================================================================

class MCPBearerAuthMiddleware(BaseHTTPMiddleware):
    """Validates Bearer tokens via Django /api/oauth/introspect/ and returns RFC 9728 401 challenge."""

    async def dispatch(self, request: Request, call_next):
        if request.url.path in ("/health", "/health/") or request.method == "OPTIONS":
            return await call_next(request)

        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return JSONResponse(
                {"error": "unauthorized", "error_description": "Bearer token required."},
                status_code=401,
                headers={"WWW-Authenticate": f'Bearer resource_metadata="{PROTECTED_RESOURCE_METADATA_URL}"'},
            )

        raw_token = auth_header[7:].strip()
        info = await introspect_token(raw_token)
        if not info or not info.get("active"):
            return JSONResponse(
                {"error": "invalid_token", "error_description": "Token is invalid, expired, or revoked."},
                status_code=401,
                headers={"WWW-Authenticate": f'Bearer error="invalid_token", resource_metadata="{PROTECTED_RESOURCE_METADATA_URL}"'},
            )

        tok_reset = current_bearer_token.set(raw_token)
        info_reset = current_token_info.set(info)
        try:
            return await call_next(request)
        finally:
            current_bearer_token.reset(tok_reset)
            current_token_info.reset(info_reset)


async def health_check(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "cenvora-mcp"})


mcp_http_app = mcp.http_app(path="/", stateless_http=True)


@asynccontextmanager
async def combined_lifespan(starlette_app: Starlette):
    await start_client_resources()
    async with mcp_http_app.lifespan(starlette_app):
        try:
            yield
        finally:
            await stop_client_resources()


app = Starlette(
    routes=[
        Route("/health", health_check, methods=["GET"]),
        Mount("/mcp", app=mcp_http_app),
    ],
    lifespan=combined_lifespan,
)
app.add_middleware(MCPBearerAuthMiddleware)


if __name__ == "__main__":
    uvicorn.run(app, host=MCP_HOST, port=MCP_PORT)
