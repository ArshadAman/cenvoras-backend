from typing import Any

from fastmcp.exceptions import ToolError

from client import cenvora_request


def _extract_results(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        results = data.get("results") or data.get("items") or []
        if isinstance(results, list):
            return [x for x in results if isinstance(x, dict)]
    return []


def _format_choices(items: list[dict[str, Any]], label_key: str = "name") -> str:
    lines = []
    for item in items[:5]:
        name = item.get(label_key) or item.get("product_name") or item.get("title") or "Unnamed"
        phone = f" ({item['phone']})" if item.get("phone") else ""
        lines.append(f"- {name}{phone} [id: {item.get('id')}]")
    return "\n".join(lines)


def _match_best(items: list[dict[str, Any]], query: str, label_key: str = "name") -> dict[str, Any] | None:
    q = query.strip().lower()
    if len(items) == 1:
        return items[0]
    exact = [i for i in items if str(i.get(label_key, "")).strip().lower() == q]
    if len(exact) == 1:
        return exact[0]
    phone_exact = [i for i in items if q and str(i.get("phone", "")).strip() == q]
    if len(phone_exact) == 1:
        return phone_exact[0]
    return None


async def resolve_customer(query: str) -> dict[str, Any]:
    """Resolve a customer by name, phone, or ID (page_size=5 cap, disambiguates safely)."""
    data = await cenvora_request(
        tool_name="resolve_customer",
        required_scope="billing:read",
        method="GET",
        path="/api/billing/customers/",
        params={"search": query, "page_size": 5},
    )
    items = _extract_results(data)
    if not items:
        raise ToolError(
            f"No customer found matching '{query}'. Ask the user to confirm spelling "
            "or create one with cenvora_create_customer."
        )
    best = _match_best(items, query, "name")
    if best:
        return best
    raise ToolError(
        f"Multiple customers match '{query}'. Ask the user which one to use:\n{_format_choices(items)}"
    )


async def resolve_vendor(query: str) -> dict[str, Any]:
    """Resolve a vendor by name, phone, or ID (page_size=5 cap, disambiguates safely)."""
    data = await cenvora_request(
        tool_name="resolve_vendor",
        required_scope="billing:read",
        method="GET",
        path="/api/billing/vendors/",
        params={"search": query, "page_size": 5},
    )
    items = _extract_results(data)
    if not items:
        raise ToolError(
            f"No vendor found matching '{query}'. Ask the user to confirm spelling "
            "or create one with cenvora_create_vendor."
        )
    best = _match_best(items, query, "name")
    if best:
        return best
    raise ToolError(
        f"Multiple vendors match '{query}'. Ask the user which one to use:\n{_format_choices(items)}"
    )


async def resolve_product(query: str) -> dict[str, Any]:
    """Resolve a product by name, SKU, or barcode (page_size=5 cap, disambiguates safely)."""
    data = await cenvora_request(
        tool_name="resolve_product",
        required_scope="inventory:read",
        method="GET",
        path="/api/inventory/products/",
        params={"search": query, "page_size": 5},
    )
    items = _extract_results(data)
    if not items:
        raise ToolError(
            f"No product found matching '{query}'. Confirm the item name or create it with cenvora_create_product."
        )
    best = _match_best(items, query, "name")
    if best:
        return best
    raise ToolError(
        f"Multiple products match '{query}'. Ask the user which one to bill:\n{_format_choices(items)}"
    )


async def resolve_invoice(query: str) -> dict[str, Any]:
    """Resolve a sales invoice by invoice number or customer query."""
    data = await cenvora_request(
        tool_name="resolve_invoice",
        required_scope="billing:read",
        method="GET",
        path="/api/billing/sales-invoices/",
        params={"search": query, "page_size": 5},
    )
    items = _extract_results(data)
    if not items:
        raise ToolError(f"No sales invoice found matching '{query}'.")
    if len(items) == 1:
        return items[0]
    exact = [i for i in items if str(i.get("invoice_number", "")).lower() == query.strip().lower()]
    if len(exact) == 1:
        return exact[0]
    lines = "\n".join(
        f"- {i.get('invoice_number')} | {i.get('customer_name', '')} | ₹{i.get('total_amount', '')} [id: {i.get('id')}]"
        for i in items[:5]
    )
    raise ToolError(f"Multiple invoices match '{query}'. Specify one:\n{lines}")
