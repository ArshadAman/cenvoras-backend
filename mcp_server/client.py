import json
import time
from contextvars import ContextVar
from typing import Any, Optional

import httpx
import redis.asyncio as aioredis
from fastmcp.exceptions import ToolError

from config import (
    CENVORA_API_BASE,
    CENVORA_PUBLIC_URL,
    CHARACTER_LIMIT,
    RATE_LIMIT_PER_MINUTE,
    REDIS_URL,
    REQUEST_TIMEOUT_SECONDS,
)
from urllib.parse import urlparse

_INTERNAL_HEADERS = {
    "X-Forwarded-Proto": "https",
    "Host": urlparse(CENVORA_PUBLIC_URL).netloc or "api.cenvora.co.in",
}

# Per-request auth context populated by HTTP middleware (stateless across instances)
current_bearer_token: ContextVar[str] = ContextVar("current_bearer_token", default="")
current_token_info: ContextVar[dict[str, Any]] = ContextVar("current_token_info", default={})

_redis_client: Optional[aioredis.Redis] = None


def _get_redis() -> Optional[aioredis.Redis]:
    global _redis_client
    if _redis_client is None and REDIS_URL:
        try:
            _redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)
        except Exception:
            return None
    return _redis_client


def truncate_payload(data: Any) -> Any:
    """Ensure responses stay within CHARACTER_LIMIT with clear pagination guidance."""
    serialized = json.dumps(data, default=str)
    if len(serialized) <= CHARACTER_LIMIT:
        return data
    if isinstance(data, list):
        kept = []
        running = 2
        for item in data:
            size = len(json.dumps(item, default=str)) + 2
            if running + size > CHARACTER_LIMIT - 300:
                break
            kept.append(item)
            running += size
        return {
            "items": kept,
            "truncated": True,
            "returned_count": len(kept),
            "total_count": len(data),
            "note": f"Response truncated to {CHARACTER_LIMIT} chars. Narrow your search query or pass a smaller limit/page.",
        }
    return {
        "preview": serialized[: CHARACTER_LIMIT - 250],
        "truncated": True,
        "note": f"Response exceeded {CHARACTER_LIMIT} chars. Request a more specific record or filter.",
    }


async def check_rate_limit(token_id: str) -> None:
    """Fixed-window per-token Redis rate limit."""
    r = _get_redis()
    if not r or not token_id:
        return
    try:
        bucket = int(time.time() // 60)
        key = f"mcp:rl:{token_id}:{bucket}"
        count = await r.incr(key)
        if count == 1:
            await r.expire(key, 120)
        if count > RATE_LIMIT_PER_MINUTE:
            raise ToolError(
                f"Rate limit exceeded ({RATE_LIMIT_PER_MINUTE} calls/minute). "
                "Wait a moment and retry."
            )
    except ToolError:
        raise
    except Exception:
        # Fail open if Redis is temporarily unreachable
        return


async def introspect_token(bearer_token: str) -> Optional[dict[str, Any]]:
    """Validate Bearer token against Django /api/oauth/introspect/."""
    if not bearer_token:
        return None
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            resp = await client.get(
                f"{CENVORA_API_BASE}/api/oauth/introspect/",
                headers={**_INTERNAL_HEADERS, "Authorization": f"Bearer {bearer_token}"},
            )
            if resp.status_code != 200:
                return None
            return resp.json()
        except Exception:
            return None


async def _record_audit(
    tool_name: str,
    status: str,
    duration_ms: int,
    idempotency_key: str = "",
    error_summary: str = "",
) -> None:
    bearer = current_bearer_token.get()
    info = current_token_info.get()
    if not bearer:
        return
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(
                f"{CENVORA_API_BASE}/api/oauth/audit/",
                headers={**_INTERNAL_HEADERS, "Authorization": f"Bearer {bearer}"},
                json={
                    "client_name": info.get("client_name", ""),
                    "tool_name": tool_name,
                    "idempotency_key": idempotency_key,
                    "status": status,
                    "duration_ms": duration_ms,
                    "error_summary": error_summary[:500],
                },
            )
    except Exception:
        pass


def _require_scope(required_scope: str) -> dict[str, Any]:
    info = current_token_info.get()
    if not info or not info.get("active"):
        raise ToolError("Authentication required. Please reconnect your Cenvora account.")
    if not info.get("plan_eligible", False):
        raise ToolError(
            "AI Connectors (MCP) require an active Cenvora Pro or Business plan. "
            "Please upgrade your subscription in Cenvora Settings."
        )
    scopes = info.get("scopes", [])
    if required_scope and required_scope not in scopes and "*" not in scopes:
        raise ToolError(
            f"Permission denied: this connection is missing the '{required_scope}' scope. "
            "Reconnect Cenvora or create a scoped API key with that permission."
        )
    return info


def _format_api_error(status_code: int, body_text: str, path: str) -> str:
    try:
        parsed = json.loads(body_text)
        if isinstance(parsed, dict):
            detail = parsed.get("detail") or parsed.get("error") or parsed
            return f"Cenvora API returned HTTP {status_code} for {path}: {json.dumps(detail, default=str)[:600]}"
    except Exception:
        pass
    return f"Cenvora API returned HTTP {status_code} for {path}. Check input parameters and retry."


async def cenvora_request(
    *,
    tool_name: str,
    required_scope: str,
    method: str,
    path: str,
    params: Optional[dict[str, Any]] = None,
    payload: Optional[dict[str, Any]] = None,
    idempotency_key: str = "",
) -> Any:
    """
    Execute an authenticated, scope-checked, rate-limited, audited call to Django DRF.
    Raises ToolError (returned as isError=true) with LLM-actionable recovery text.
    """
    start = time.monotonic()
    try:
        info = _require_scope(required_scope)
        await check_rate_limit(info.get("token_id", ""))
    except ToolError as exc:
        await _record_audit(tool_name, "denied", int((time.monotonic() - start) * 1000), idempotency_key, str(exc))
        raise

    bearer = current_bearer_token.get()
    headers = {**_INTERNAL_HEADERS, "Authorization": f"Bearer {bearer}", "X-Cenvora-Source": "mcp"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key

    url = f"{CENVORA_API_BASE}{path}"
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
            resp = await client.request(
                method=method.upper(),
                url=url,
                headers=headers,
                params={k: v for k, v in (params or {}).items() if v is not None and v != ""},
                json=payload,
            )
    except httpx.TimeoutException:
        msg = f"Timed out calling {path}. The operation may still be processing; verify before retrying."
        await _record_audit(tool_name, "error", int((time.monotonic() - start) * 1000), idempotency_key, msg)
        raise ToolError(msg)
    except Exception:
        msg = f"Could not reach Cenvora backend for {path}. Please try again shortly."
        await _record_audit(tool_name, "error", int((time.monotonic() - start) * 1000), idempotency_key, msg)
        raise ToolError(msg)

    elapsed_ms = int((time.monotonic() - start) * 1000)
    if resp.status_code >= 400:
        msg = _format_api_error(resp.status_code, resp.text, path)
        await _record_audit(tool_name, "error", elapsed_ms, idempotency_key, msg)
        raise ToolError(msg)

    await _record_audit(tool_name, "success", elapsed_ms, idempotency_key)
    if not resp.content:
        return {"ok": True, "status_code": resp.status_code}
    try:
        return truncate_payload(resp.json())
    except Exception:
        return {"ok": True, "text": resp.text[:CHARACTER_LIMIT]}
