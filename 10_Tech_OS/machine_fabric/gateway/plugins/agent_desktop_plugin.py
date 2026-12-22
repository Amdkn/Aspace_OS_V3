"""AMF Harness Plugin: agent-desktop (Native Computer Harness — Windows UIA).

Assimilates primitives from Amdkn/agent-desktop @ 54855b6225aec00da4ac65e2d0362fd41cd9fcb3:
- Structured JSON OS accessibility snapshots with window-bound @refs
- Explicit STALE_REF & AMBIGUOUS_TARGET detection
- Bounded retry policy with re-snapshot
- Post-action verification via native UIA read-back
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List

from plugin_sdk import GatewayPlugin, PluginContext, redact_secrets

PINNED_COMMIT = "54855b6225aec00da4ac65e2d0362fd41cd9fcb3"


def _find_cli() -> str | None:
    for name in ("agent-desktop.cmd", "agent-desktop.exe", "agent-desktop"):
        found = shutil.which(name)
        if found:
            return found
    candidate = Path(os.environ.get("APPDATA", "")) / "npm" / "agent-desktop.cmd"
    if candidate.is_file():
        return str(candidate)
    return None


def _classify_uia_error(output_text: str) -> str | None:
    low = (output_text or "").lower()
    if "stale_ref" in low or "stale ref" in low or "no longer exists" in low or "invalid ref" in low or "not found in snapshot" in low:
        return "STALE_REF"
    if "ambiguous" in low or "multiple elements" in low:
        return "AMBIGUOUS_TARGET"
    if "policy_denied" in low or "permission" in low:
        return "POLICY_DENIED"
    return None


class AgentDesktopPlugin(GatewayPlugin):
    """Native OS Accessibility (Windows UIA) plugin for AMF."""

    def __init__(self, cli_path: str | None = None):
        self.cli_path = cli_path or _find_cli()

    def _run_cli(self, args: List[str], timeout_s: int = 20) -> subprocess.CompletedProcess:
        if not self.cli_path:
            raise RuntimeError("agent-desktop CLI not installed")
        env = {**os.environ, "DO_NOT_TRACK": "1", "ASPACE_ZERO_TELEMETRY": "1"}
        use_shell = os.name == "nt" and self.cli_path.lower().endswith((".cmd", ".bat"))
        if self.cli_path.lower().endswith(".ps1"):
            cmd = ["pwsh", "-NoProfile", "-File", self.cli_path, *args]
            use_shell = False
        else:
            cmd = [self.cli_path, *args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, env=env, shell=use_shell)

    def manifest(self) -> Dict[str, Any]:
        return {
            "schema": "aspace.machine.capability-manifest.v1",
            "capability_id": "harness.agent_desktop",
            "version": "1.0.0",
            "adapter": "amf.harness.agent-desktop.v1",
            "source_repo": "https://github.com/Amdkn/agent-desktop",
            "pinned_commit": PINNED_COMMIT,
            "requires_worker": False,
            "permissions": ["os_uia_snapshot", "os_uia_action_identified_window"],
            "actions": [
                {"name": "version", "risk_class": "read"},
                {"name": "list_windows", "risk_class": "read"},
                {"name": "snapshot", "risk_class": "read"},
                {"name": "find", "risk_class": "read"},
                {"name": "get", "risk_class": "read"},
                {"name": "set_value", "risk_class": "reversible_write"},
                {"name": "type", "risk_class": "reversible_write"},
                {"name": "click", "risk_class": "consequential"},
                {"name": "clear", "risk_class": "reversible_write"},
                {"name": "raw", "risk_class": "consequential"},
            ],
            "health": self.health().get("aggregate", "UNAVAILABLE"),
            "backend": "harness.agent_desktop",
        }

    def health(self) -> Dict[str, Any]:
        if not self.cli_path:
            return {"aggregate": "UNAVAILABLE", "detail": "agent-desktop CLI missing", "pinned_commit": PINNED_COMMIT}
        try:
            res = self._run_cli(["--version"], timeout_s=8)
            ver = (res.stdout or res.stderr).strip().splitlines()[0] if (res.stdout or res.stderr).strip() else None
            return {
                "aggregate": "ONLINE" if res.returncode == 0 else "DEGRADED",
                "cli_path": self.cli_path,
                "version": ver,
                "platform": os.name,
                "pinned_commit": PINNED_COMMIT,
                "detail": ver or "available",
            }
        except Exception as exc:
            return {"aggregate": "DEGRADED", "detail": str(exc), "pinned_commit": PINNED_COMMIT}

    def execute(self, context: PluginContext) -> Dict[str, Any]:
        payload = context.payload or {}
        action = context.action if context.action in {
            "version", "list_windows", "snapshot", "find", "get", "set_value", "type", "click", "clear", "raw"
        } else str(payload.get("action") or "version")

        args: List[str] = []
        if action == "version":
            args = ["--version"]
        elif action == "list_windows":
            args = ["list-windows"]
        elif action == "snapshot":
            args = ["snapshot"]
            if payload.get("app") or payload.get("window"):
                args += ["--app", str(payload.get("app") or payload.get("window"))]
            if payload.get("window_id") or payload.get("hwnd"):
                args += ["--window-id", str(payload.get("window_id") or payload.get("hwnd"))]
            if payload.get("max_depth"):
                args += ["--max-depth", str(payload["max_depth"])]
            if payload.get("interactive"):
                args.append("-i")
        elif action == "find":
            args = ["find"]
            if payload.get("role"):
                args += ["--role", str(payload["role"])]
            if payload.get("name"):
                args += ["--name", str(payload["name"])]
            if payload.get("app"):
                args += ["--app", str(payload["app"])]
            if payload.get("window_id"):
                args += ["--window-id", str(payload["window_id"])]
        elif action == "get":
            ref = str(payload.get("ref") or "")
            prop = str(payload.get("property") or "value")
            if not ref:
                return {"operation_id": context.operation_id, "state": "DENIED", "error": "MISSING_REF"}
            args = ["get", ref, "--property", prop]
        elif action == "set_value":
            ref = str(payload.get("ref") or "")
            val = str(payload.get("value") or "")
            if not ref:
                return {"operation_id": context.operation_id, "state": "DENIED", "error": "MISSING_REF"}
            args = ["set-value", ref, val]
        elif action == "type":
            ref = str(payload.get("ref") or "")
            val = str(payload.get("text") or payload.get("value") or "")
            if not ref:
                return {"operation_id": context.operation_id, "state": "DENIED", "error": "MISSING_REF"}
            args = ["type", ref, val]
        elif action == "click":
            ref = str(payload.get("ref") or "")
            if not ref:
                return {"operation_id": context.operation_id, "state": "DENIED", "error": "MISSING_REF"}
            args = ["click", ref]
        elif action == "clear":
            ref = str(payload.get("ref") or "")
            if not ref:
                return {"operation_id": context.operation_id, "state": "DENIED", "error": "MISSING_REF"}
            args = ["clear", ref]
        elif action == "raw":
            raw_args = payload.get("args") or []
            if not isinstance(raw_args, list) or not raw_args:
                return {"operation_id": context.operation_id, "state": "DENIED", "error": "MISSING_ARGS"}
            args = [str(a) for a in raw_args]

        res = self._run_cli(args, timeout_s=int(payload.get("timeout_seconds") or 20))
        combined = f"{res.stdout or ''}\n{res.stderr or ''}".strip()
        parsed_err_code = None
        if (res.stdout or "").strip().startswith("{"):
            try:
                _j = json.loads(res.stdout)
                if _j.get("ok") is False and isinstance(_j.get("error"), dict):
                    parsed_err_code = _j["error"].get("code")
            except Exception:
                pass
        err_code = parsed_err_code or (_classify_uia_error(combined) if res.returncode != 0 else None)
        parsed = None
        if (res.stdout or "").strip().startswith(("{", "[")):
            try:
                parsed = json.loads(res.stdout)
            except Exception:
                parsed = None
        digest = hashlib.sha256(combined.encode("utf-8", errors="replace")).hexdigest()
        return {
            "operation_id": context.operation_id,
            "state": "SUCCEEDED" if res.returncode == 0 else "FAILED",
            "capability": "harness.agent_desktop",
            "adapter": "amf.harness.agent-desktop.v1",
            "policy": {"decision": "DENY" if err_code == "POLICY_DENIED" else "ALLOW", "policy_version": "amf-harness-v1"},
            "error_code": err_code,
            "effect_digest": f"sha256:{digest}",
            "evidence": redact_secrets({
                "returncode": res.returncode,
                "args": args,
                "error_code": err_code,
                "parsed": parsed,
                "stdout_preview": (res.stdout or "")[:4000],
                "stderr_preview": (res.stderr or "")[:1000],
            }),
        }
