from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    code: str
    message: str
    retryable: bool = False
    data: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "data": self.data or {},
        }


# Canonical error codes (extend as needed)
AUTH_REQUIRED = "AUTH_REQUIRED"
AUTH_FAILED = "AUTH_FAILED"
AUTH_SESSION_EXPIRED = "AUTH_SESSION_EXPIRED"

NET_TIMEOUT = "NET_TIMEOUT"
NET_BLOCKED = "NET_BLOCKED"
NET_ERROR = "NET_ERROR"

PARSE_SELECTOR_MISSING = "PARSE_SELECTOR_MISSING"
PARSE_EMPTY_CONTENT = "PARSE_EMPTY_CONTENT"

LLM_TIMEOUT = "LLM_TIMEOUT"
LLM_BAD_JSON = "LLM_BAD_JSON"
LLM_RATE_LIMIT = "LLM_RATE_LIMIT"

PUSH_RATE_LIMIT = "PUSH_RATE_LIMIT"
PUSH_WEBHOOK_INVALID = "PUSH_WEBHOOK_INVALID"
PUSH_ERROR = "PUSH_ERROR"

SYS_DB_LOCKED = "SYS_DB_LOCKED"
SYS_ERROR = "SYS_ERROR"

