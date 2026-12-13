import asyncio
import hashlib
import json
import logging
import time
import uuid
from contextvars import ContextVar
from typing import Any, Optional
from urllib.parse import urlparse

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

# Structured JSON logger for observability & directory health tracking
logger = logging.getLogger("cenvora.mcp")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

_INTERNAL_HEADERS = {
    "X-Forwarded-Proto": "https",
    "Host": urlparse(CENVORA_PUBLIC_URL).netloc or "api.cenvora.co.in",
}

# Tiered timeouts (seconds) — fail fast, never stall 192m RAM container
TIMEOUT_INTROSPECT = 2.0
TIMEOUT_READ = 5.0
TIMEOUT_WRITE = 10.0
TIMEOUT_EXPORT = 20.0

# Redis TTLs (seconds)
INTROSPECT_CACHE_TTL = 30
IDEMPOTENCY_TTL = 86400
IDEMPOTENCY_LOCK_TTL = 60
CONFIRMATION_TOKEN_TTL = 300

# Per-request auth context (stateless across instances)
current_bearer_token: ContextVar[str] = ContextVar("current_bearer_token", default="")
current_token_info: ContextVar[dict[str, Any]] = ContextVar("current_token_info", default={})

_redis_client: Optional[aioredis.Redis] = None
_http_client: Optional[httpx.AsyncClient] = None
_audit_queue: Optional[asyncio.Queue] = None
_audit_worker_task: Optional[asyncio.Task] = None


# =============================================================================
# Sliding-Window Circuit Breaker (CLOSED -> OPEN -> HALF-OPEN)
# =============================================================================

class _CircuitBreaker:
    def __init__(self, failure_threshold: int = 5, recovery_seconds: float = 30.0):
        self.failure_threshold = failure_threshold
        self.recovery_seconds = recovery_seconds
        self.consecutive_failures = 0
        self.opened_at: Optional[float] = None

    def allow_request(self) -> bool:
        if self.opened_at is None:
            return True
        if (time.monotonic() - self.opened_at) >= self.recovery_seconds:
            return True  # HALF-OPEN probe
        return False

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.opened_at = None

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.failure_threshold:
            self.opened_at = time.monotonic()


_backend_breaker = _CircuitBreaker(failure_threshold=6, recovery_seconds=25.0)


# =============================================================================
# Singleton Lifespan Management (Pooled HTTP Client + Async Audit Worker)
# =============================================================================

def _get_redis() -> Optional[aioredis.Redis]:
    global _redis_client
    if _redis_client is None and REDIS_URL:
        try:
            _redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)
        except Exception:
            return None
    return _redis_client


def get_http_client() -> httpx.AsyncClient:
    """Return shared pooled httpx.AsyncClient (reuses keep-alive TCP connections)."""
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=30, max_keepalive_connections=15),
            timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS, connect=3.0),
        )
    return _http_client


async def _audit_worker() -> None:
    assert _audit_queue is not None
    while True:
        item = await _audit_queue.get()
        if item is None:
            _audit_queue.task_done()
            break
        bearer, payload = item
        try:
            client = get_http_client()
            await client.post(
                f"{CENVORA_API_BASE}/api/oauth/audit/",
                headers={**_INTERNAL_HEADERS, "Authorization": f"Bearer {bearer}"},
                json=payload,
                timeout=3.0,
            )
        except Exception:
            pass
        finally:
            _audit_queue.task_done()


async def start_client_resources() -> None:
    """Called on ASGI lifespan startup."""
    global _audit_queue, _audit_worker_task
    get_http_client()
    if _audit_queue is None:
        _audit_queue = asyncio.Queue(maxsize=500)
    if _audit_worker_task is None or _audit_worker_task.done():
        _audit_worker_task = asyncio.create_task(_audit_worker())


async def stop_client_resources() -> None:
    """Graceful drain & cleanup on ASGI lifespan shutdown."""
    global _http_client, _audit_worker_task, _redis_client
    if _audit_queue is not None and _audit_worker_task is not None and not _audit_worker_task.done():
        try:
            _audit_queue.put_nowait(None)
            await asyncio.wait_for(_audit_worker_task, timeout=3.0)
        except Exception:
            _audit_worker_task.cancel()
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
        _http_client = None
    if _redis_client is not None:
        try:
            await _redis_client.aclose()
        except Exception:
            pass
        _redis_client = None


def _log_event(trace_id: str, tool_name: str, status: str, latency_ms: int, tenant: str = "", error: str = "") -> None:
    logger.info(
        json.dumps(
            {
                "trace_id": trace_id,
                "tool": tool_name,
                "status": status,
                "latency_ms": latency_ms,
                "tenant": tenant,
                "error": error[:200] if error else "",
            }
        )
    )


def _enqueue_audit(
    tool_name: str,
    status: str,
    duration_ms: int,
    idempotency_key: str = "",
    error_summary: str = "",
) -> None:
    bearer = current_bearer_token.get()
    info = current_token_info.get()
    if not bearer or _audit_queue is None:
        return
    payload = {
        "client_name": info.get("client_name", ""),
        "tool_name": tool_name,
        "idempotency_key": idempotency_key,
        "status": status,
        "duration_ms": duration_ms,
        "error_summary": error_summary[:500],
    }
    try:
        _audit_queue.put_nowait((bearer, payload))
    except asyncio.QueueFull:
        pass


# =============================================================================
# Token Introspection Cache (30s TTL) + Active Invalidation Helper
# =============================================================================

def _token_cache_key(bearer_token: str) -> str:
    digest = hashlib.sha256(bearer_token.encode("utf-8")).hexdigest()
    return f"mcp:introspect:{digest}"


async def introspect_token(bearer_token: str) -> Optional[dict[str, Any]]:
    """Validate Bearer token against Redis cache (30s TTL) then Django /api/oauth/introspect/."""
    if not bearer_token:
        return None

    r = _get_redis()
    cache_key = _token_cache_key(bearer_token)
    if r is not None:
        try:
            cached = await r.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            pass

    client = get_http_client()
    try:
        resp = await client.get(
            f"{CENVORA_API_BASE}/api/oauth/introspect/",
            headers={**_INTERNAL_HEADERS, "Authorization": f"Bearer {bearer_token}"},
            timeout=TIMEOUT_INTROSPECT,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if r is not None and data.get("active"):
            try:
                await r.set(cache_key, json.dumps(data), ex=INTROSPECT_CACHE_TTL)
            except Exception:
                pass
        return data
    except Exception:
        return None


# =============================================================================
# Tamper-Proof Confirmation Tokens (External / Statutory Actions)
# =============================================================================

def _payload_hash(tool_name: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps({"tool": tool_name, "payload": payload}, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def create_confirmation_preview(tool_name: str, payload: dict[str, Any], summary: str) -> dict[str, Any]:
    """Issue a 5-minute single-use confirmation_token bound to exact user + payload hash."""
    info = current_token_info.get()
    user_id = str(info.get("user_id", "anon"))
    token = f"cfm_{uuid.uuid4().hex[:20]}"
    record = {
        "user_id": user_id,
        "tool_name": tool_name,
        "payload_hash": _payload_hash(tool_name, payload),
    }
    r = _get_redis()
    if r is not None:
        try:
            await r.set(f"mcp:cfm:{token}", json.dumps(record), ex=CONFIRMATION_TOKEN_TTL)
        except Exception:
            pass
    return {
        "status": "confirmation_required",
        "tool": tool_name,
        "preview": summary,
        "confirmation_token": token,
        "expires_in_seconds": CONFIRMATION_TOKEN_TTL,
        "instruction": (
            "Show this preview to the user. Only after the user explicitly approves, "
            f"re-call {tool_name} with confirm=true and confirmation_token='{token}' using the exact same parameters."
        ),
    }


async def verify_confirmation_token(tool_name: str, payload: dict[str, Any], confirmation_token: str) -> None:
    """Verify single-use confirmation_token matches user + exact payload hash."""
    if not confirmation_token:
        raise ToolError(
            f"Confirmation required: first call {tool_name} with confirm=false to get a preview "
            "and confirmation_token, then pass it after user approval."
        )
    r = _get_redis()
    if r is None:
        return  # Graceful degrade if Redis is unavailable
    key = f"mcp:cfm:{confirmation_token}"
    try:
        raw = await r.get(key)
        if not raw:
            raise ToolError(
                "Invalid or expired confirmation_token. Call the tool with confirm=false to generate a fresh preview."
            )
        record = json.loads(raw)
        user_id = str(current_token_info.get().get("user_id", "anon"))
        expected_hash = _payload_hash(tool_name, payload)
        if record.get("user_id") != user_id or record.get("tool_name") != tool_name:
            raise ToolError("confirmation_token does not belong to this user or action.")
        if record.get("payload_hash") != expected_hash:
            raise ToolError(
                "Parameters changed after preview! Call the tool with confirm=false again so the user approves the updated details."
            )
        await r.delete(key)  # Single-use consumption
    except ToolError:
        raise
    except Exception:
        return


# =============================================================================
# Payload Truncation, Rate Limit, Scope Guard & Idempotency
# =============================================================================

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
                f"Rate limit exceeded ({RATE_LIMIT_PER_MINUTE} calls/minute). Wait a moment and retry."
            )
    except ToolError:
        raise
    except Exception:
        return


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


def _select_timeout(method: str, path: str, timeout: Optional[float]) -> float:
    if timeout is not None:
        return timeout
    if "pdf" in path or "export" in path or "gstr" in path:
        return TIMEOUT_EXPORT
    return TIMEOUT_READ if method.upper() == "GET" else TIMEOUT_WRITE


async def cenvora_request(
    *,
    tool_name: str,
    required_scope: str,
    method: str,
    path: str,
    params: Optional[dict[str, Any]] = None,
    payload: Optional[dict[str, Any]] = None,
    idempotency_key: str = "",
    timeout: Optional[float] = None,
) -> Any:
    """
    Execute an authenticated, scope-checked, rate-limited, circuit-broken,
    idempotent, non-blocking-audited call to Django DRF via pooled HTTP client.
    """
    start = time.monotonic()
    trace_id = uuid.uuid4().hex[:12]
    info = current_token_info.get()
    tenant = str(info.get("user_id", ""))

    try:
        info = _require_scope(required_scope)
        tenant = str(info.get("user_id", ""))
        await check_rate_limit(info.get("token_id", ""))
    except ToolError as exc:
        elapsed = int((time.monotonic() - start) * 1000)
        _enqueue_audit(tool_name, "denied", elapsed, idempotency_key, str(exc))
        _log_event(trace_id, tool_name, "denied", elapsed, tenant, str(exc))
        raise

    if not _backend_breaker.allow_request():
        msg = "Cenvora backend is temporarily unavailable (circuit breaker open). Retry in ~25 seconds."
        elapsed = int((time.monotonic() - start) * 1000)
        _enqueue_audit(tool_name, "error", elapsed, idempotency_key, msg)
        _log_event(trace_id, tool_name, "circuit_open", elapsed, tenant, msg)
        raise ToolError(msg)

    # Server-side idempotency guard for mutating calls
    r = _get_redis()
    idem_cache_key = ""
    if idempotency_key and method.upper() in ("POST", "PUT", "PATCH", "DELETE") and r is not None:
        idem_cache_key = f"mcp:idem:{tenant}:{tool_name}:{idempotency_key}"
        try:
            existing = await r.get(idem_cache_key)
            if existing == "__IN_PROGRESS__":
                raise ToolError(
                    "This exact request is already in progress. Do not retry until it finishes."
                )
            if existing:
                return json.loads(existing)
            await r.set(idem_cache_key, "__IN_PROGRESS__", ex=IDEMPOTENCY_LOCK_TTL, nx=True)
        except ToolError:
            raise
        except Exception:
            idem_cache_key = ""

    bearer = current_bearer_token.get()
    headers = {
        **_INTERNAL_HEADERS,
        "Authorization": f"Bearer {bearer}",
        "X-Cenvora-Source": "mcp",
        "X-Trace-Id": trace_id,
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key

    url = f"{CENVORA_API_BASE}{path}"
    req_timeout = _select_timeout(method, path, timeout)

    try:
        client = get_http_client()
        resp = await client.request(
            method=method.upper(),
            url=url,
            headers=headers,
            params={k: v for k, v in (params or {}).items() if v is not None and v != ""},
            json=payload,
            timeout=req_timeout,
        )
    except httpx.TimeoutException:
        _backend_breaker.record_failure()
        if idem_cache_key and r is not None:
            try:
                await r.delete(idem_cache_key)
            except Exception:
                pass
        msg = f"Timed out calling {path} after {req_timeout}s. Verify status before retrying writes."
        elapsed = int((time.monotonic() - start) * 1000)
        _enqueue_audit(tool_name, "error", elapsed, idempotency_key, msg)
        _log_event(trace_id, tool_name, "timeout", elapsed, tenant, msg)
        raise ToolError(msg)
    except Exception:
        _backend_breaker.record_failure()
        if idem_cache_key and r is not None:
            try:
                await r.delete(idem_cache_key)
            except Exception:
                pass
        msg = f"Could not reach Cenvora backend for {path}. Please try again shortly."
        elapsed = int((time.monotonic() - start) * 1000)
        _enqueue_audit(tool_name, "error", elapsed, idempotency_key, msg)
        _log_event(trace_id, tool_name, "error", elapsed, tenant, msg)
        raise ToolError(msg)

    elapsed_ms = int((time.monotonic() - start) * 1000)
    if resp.status_code >= 500:
        _backend_breaker.record_failure()
    else:
        _backend_breaker.record_success()

    if resp.status_code >= 400:
        if idem_cache_key and r is not None:
            try:
                await r.delete(idem_cache_key)
            except Exception:
                pass
        msg = _format_api_error(resp.status_code, resp.text, path)
        _enqueue_audit(tool_name, "error", elapsed_ms, idempotency_key, msg)
        _log_event(trace_id, tool_name, f"http_{resp.status_code}", elapsed_ms, tenant, msg)
        raise ToolError(msg)

    _enqueue_audit(tool_name, "success", elapsed_ms, idempotency_key)
    _log_event(trace_id, tool_name, "success", elapsed_ms, tenant)

    if not resp.content:
        result: Any = {"ok": True, "status_code": resp.status_code}
    else:
        try:
            result = truncate_payload(resp.json())
        except Exception:
            result = {"ok": True, "text": resp.text[:CHARACTER_LIMIT]}

    if idem_cache_key and r is not None:
        try:
            await r.set(idem_cache_key, json.dumps(result, default=str), ex=IDEMPOTENCY_TTL)
        except Exception:
            pass

    return result
