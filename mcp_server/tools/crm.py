from typing import Any, Optional
from fastmcp import FastMCP
from client import cenvora_request


def register_crm_tools(mcp: FastMCP) -> None:
    @mcp.tool(
        name="cenvora_search_leads",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_search_leads(
        query: Optional[str] = None,
        stage: Optional[str] = None,
        limit: int = 20,
    ) -> Any:
        """Search CRM leads by name, phone, email, company, or pipeline stage."""
        return await cenvora_request(
            tool_name="cenvora_search_leads",
            required_scope="crm:read",
            method="GET",
            path="/api/lead-ops/leads/",
            params={"search": query, "stage": stage, "page_size": limit},
        )

    @mcp.tool(
        name="cenvora_get_lead",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_lead(lead_id: str) -> Any:
        """Fetch detailed profile and activity info for a single CRM lead."""
        return await cenvora_request(
            tool_name="cenvora_get_lead",
            required_scope="crm:read",
            method="GET",
            path=f"/api/lead-ops/leads/{lead_id}/",
        )

    @mcp.tool(
        name="cenvora_create_lead",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_create_lead(
        name: str,
        phone: Optional[str] = None,
        email: Optional[str] = None,
        company: Optional[str] = None,
        source: Optional[str] = None,
        notes: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """Create a new lead in Cenvora CRM."""
        payload = {
            "name": name,
            "phone": phone or "",
            "email": email or "",
            "company": company or "",
            "source": source or "ai_connector",
            "notes": notes or "",
        }
        return await cenvora_request(
            tool_name="cenvora_create_lead",
            required_scope="crm:write",
            method="POST",
            path="/api/lead-ops/leads/",
            payload=payload,
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_update_lead_stage",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_update_lead_stage(lead_id: str, stage: str, notes: Optional[str] = None) -> Any:
        """Move a CRM lead to a new pipeline stage (e.g. contacted, qualified, won, lost)."""
        payload: dict[str, Any] = {"stage": stage}
        if notes:
            payload["notes"] = notes
        return await cenvora_request(
            tool_name="cenvora_update_lead_stage",
            required_scope="crm:write",
            method="PATCH",
            path=f"/api/lead-ops/leads/{lead_id}/",
            payload=payload,
        )

    @mcp.tool(
        name="cenvora_log_lead_activity",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    async def cenvora_log_lead_activity(
        lead_id: str,
        activity_type: str,
        summary: str,
        due_date: Optional[str] = None,
    ) -> Any:
        """Log a call, meeting, note, or follow-up task against a CRM lead."""
        payload = {"lead": lead_id, "task_type": activity_type, "title": summary, "due_date": due_date}
        return await cenvora_request(
            tool_name="cenvora_log_lead_activity",
            required_scope="crm:write",
            method="POST",
            path="/api/crm/tasks/",
            payload={k: v for k, v in payload.items() if v is not None},
        )

    @mcp.tool(
        name="cenvora_list_followups",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_list_followups(status: Optional[str] = "pending", limit: int = 25) -> Any:
        """List upcoming or overdue CRM follow-up tasks."""
        return await cenvora_request(
            tool_name="cenvora_list_followups",
            required_scope="crm:read",
            method="GET",
            path="/api/crm/tasks/",
            params={"status": status, "page_size": limit},
        )
