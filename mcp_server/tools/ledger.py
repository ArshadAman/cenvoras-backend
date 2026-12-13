from typing import Any, Optional
from fastmcp import FastMCP
from client import cenvora_request


def register_ledger_tools(mcp: FastMCP) -> None:
    @mcp.tool(
        name="cenvora_get_trial_balance",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_trial_balance(as_of_date: Optional[str] = None) -> Any:
        """Get the current Trial Balance (debits vs credits by account)."""
        return await cenvora_request(
            tool_name="cenvora_get_trial_balance",
            required_scope="ledger:read",
            method="GET",
            path="/api/ledger/trial-balance/",
            params={"date": as_of_date},
        )

    @mcp.tool(
        name="cenvora_get_party_ledger",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_party_ledger(
        account_id: str,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
    ) -> Any:
        """Fetch chronological ledger statement for a customer, vendor, or GL account."""
        return await cenvora_request(
            tool_name="cenvora_get_party_ledger",
            required_scope="ledger:read",
            method="GET",
            path="/api/ledger/general-ledger-entries/",
            params={"account": account_id, "date_from": date_from, "date_to": date_to},
        )

    @mcp.tool(
        name="cenvora_list_unreconciled_bank_txns",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_list_unreconciled_bank_txns(limit: int = 30) -> Any:
        """List bank transactions that have not yet been reconciled against ledger entries."""
        return await cenvora_request(
            tool_name="cenvora_list_unreconciled_bank_txns",
            required_scope="ledger:read",
            method="GET",
            path="/api/ledger/bank-deposit/summary/",
            params={"page_size": limit},
        )

    @mcp.tool(
        name="cenvora_create_journal_draft",
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_create_journal_draft(
        description: str,
        lines: list[dict[str, Any]],
        entry_date: Optional[str] = None,
        idempotency_key: str = "",
    ) -> Any:
        """
        Create a balanced double-entry journal draft (total debits must equal total credits).
        Each line needs account, debit, and credit.
        """
        payload = {"description": description, "lines": lines, "date": entry_date, "status": "draft"}
        return await cenvora_request(
            tool_name="cenvora_create_journal_draft",
            required_scope="ledger:write",
            method="POST",
            path="/api/ledger/create-journal-entry/",
            payload={k: v for k, v in payload.items() if v is not None},
            idempotency_key=idempotency_key,
        )

    @mcp.tool(
        name="cenvora_get_pnl_summary",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    async def cenvora_get_pnl_summary(date_from: Optional[str] = None, date_to: Optional[str] = None) -> Any:
        """Get Profit & Loss summary (revenue, COGS, expenses, net profit) for a period."""
        return await cenvora_request(
            tool_name="cenvora_get_pnl_summary",
            required_scope="ledger:read",
            method="GET",
            path="/api/reports/profit-loss/",
            params={"date_from": date_from, "date_to": date_to},
        )
