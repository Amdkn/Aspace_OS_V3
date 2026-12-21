from abc import ABC, abstractmethod
import re
from typing import Any, Dict, List, Optional


SECRET_PATTERNS = [
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "[REDACTED_JWT]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[REDACTED]"),
]

SENSITIVE_KEYS = {
    "password",
    "secret",
    "token",
    "api_key",
    "apikey",
    "private_key",
    "authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
}


def redact_secrets(value: Any) -> Any:
    """Recursively strips secret keys and secret-like strings from receipts and logs."""
    if isinstance(value, str):
        out = value
        for rx, repl in SECRET_PATTERNS:
            out = rx.sub(repl, out)
        return out
    if isinstance(value, list):
        return [redact_secrets(v) for v in value]
    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in value.items():
            if str(k).lower() in SENSITIVE_KEYS:
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = redact_secrets(v)
        return cleaned
    return value


def contains_secret(value: Any) -> bool:
    """Returns True if any secret-like pattern appears in value."""
    if isinstance(value, str):
        return any(rx.search(value) for rx, _ in SECRET_PATTERNS)
    if isinstance(value, list):
        return any(contains_secret(v) for v in value)
    if isinstance(value, dict):
        for k, v in value.items():
            if str(k).lower() in SENSITIVE_KEYS and v not in ("[REDACTED]", "", None):
                return True
            if contains_secret(v):
                return True
    return False


class PluginError(Exception):
    """Base exception for plugin failures."""
    pass


class PluginContext:
    """Provides execution context to the plugin."""
    def __init__(self, operation_id: str, action: str, payload: Dict[str, Any]):
        self.operation_id = operation_id
        self.action = action
        self.payload = payload
        self.state: Dict[str, Any] = {}


class MockPluginContext(PluginContext):
    """A mock context for testing plugins."""
    def __init__(self, operation_id: str = "mock-op", action: str = "execute", payload: Optional[Dict[str, Any]] = None):
        super().__init__(operation_id, action, payload or {})
        self.log: List[str] = []

    def record_log(self, message: str):
        self.log.append(message)


class GatewayPlugin(ABC):
    """
    Base class for a Gateway Plugin.
    Provides typed hooks for discovering, inspecting, preparing, observing,
    executing, reconciling, compensating, and cleaning up operations.
    """

    @abstractmethod
    def manifest(self) -> Dict[str, Any]:
        """Returns the capability manifest."""
        pass

    @abstractmethod
    def health(self) -> Dict[str, Any]:
        """Returns the health contract of the plugin."""
        pass

    def discovery(self) -> Dict[str, Any]:
        """Returns dynamic capability metadata discovered at runtime."""
        return {"manifest": self.manifest(), "health": self.health()}

    def inspect(self, payload: Dict[str, Any]) -> bool:
        """Inspects the payload to determine if it is valid for this plugin."""
        return True

    def prepare(self, context: PluginContext) -> None:
        """Prepares for execution (e.g., allocating resources, parsing payload)."""
        pass

    @abstractmethod
    def execute(self, context: PluginContext) -> Dict[str, Any]:
        """Executes the main operation."""
        pass

    def observe(self, context: PluginContext, partial_receipt: Dict[str, Any]) -> None:
        """Observes the result of the execution."""
        pass

    def reconcile(self, context: PluginContext, receipt: Dict[str, Any]) -> Dict[str, Any]:
        """Reconciles the execution state and returns a complete receipt."""
        return receipt

    def compensate(self, context: PluginContext, receipt: Dict[str, Any]) -> Dict[str, Any]:
        """Optional compensation hook when a reversible effect must be rolled back."""
        return {"compensated": False, "reason": "NOT_IMPLEMENTED", "operation_id": context.operation_id}

    def cleanup(self, context: PluginContext) -> None:
        """Cleans up resources after execution, observation, and reconciliation."""
        pass
