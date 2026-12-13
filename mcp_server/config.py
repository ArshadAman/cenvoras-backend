import os


CENVORA_API_BASE = os.environ.get("CENVORA_API_BASE", "http://web:8000").rstrip("/")
CENVORA_PUBLIC_URL = os.environ.get("CENVORA_PUBLIC_URL", "https://api.cenvora.co.in").rstrip("/")
MCP_RESOURCE_URI = os.environ.get("MCP_RESOURCE_URI", f"{CENVORA_PUBLIC_URL}/mcp").rstrip("/")
PROTECTED_RESOURCE_METADATA_URL = os.environ.get(
    "MCP_PROTECTED_RESOURCE_METADATA_URL",
    f"{CENVORA_PUBLIC_URL}/.well-known/oauth-protected-resource",
)
REDIS_URL = os.environ.get("MCP_REDIS_URL", os.environ.get("REDIS_URL", "redis://redis:6379/2"))
CHARACTER_LIMIT = int(os.environ.get("MCP_CHARACTER_LIMIT", "25000"))
RATE_LIMIT_PER_MINUTE = int(os.environ.get("MCP_RATE_LIMIT_PER_MINUTE", "60"))
MCP_HOST = os.environ.get("MCP_HOST", "0.0.0.0")
MCP_PORT = int(os.environ.get("MCP_PORT", "8010"))
REQUEST_TIMEOUT_SECONDS = float(os.environ.get("MCP_REQUEST_TIMEOUT_SECONDS", "25.0"))
