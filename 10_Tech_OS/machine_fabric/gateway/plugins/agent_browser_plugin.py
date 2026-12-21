"""AMF Harness Plugin: agent-browser (Semantic Browser Harness).

Assimilates primitives from Amdkn/agent-browser @ f88c40b7ed7c2344af54b804b440b11169f98906:
- Semantic accessibility tree snapshots & @ref targeting
- Session isolation policy enforcement (zero silent isolated launch in elephant mode)
- Zero telemetry env flags
- Post-action verification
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

PINNED_COMMIT = "f88c40b7ed7c2344af54b804b440b11169f98906"


def _find_cli() -> str | None:
    for name in ("agent-browser.cmd", "agent-browser.exe", "agent-browser"):
        found = shutil.which(name)
        if found:
            return found
    candidate = Path(os.environ.get("APPDATA", "")) / "npm" / "agent-browser.cmd"
    if candidate.is_file():
        return str(candidate)
    return None


class AgentBrowserPlugin(GatewayPlugin):
    """Semantic Browser Harness plugin for AMF."""

    def __init__(self, cli_path: str | None = None):
        self.cli_path = cli_path or _find_cli()

    def _run_cli(self, args: List[str], timeout_s: int = 25) -> subprocess.CompletedProcess:
        if not self.cli_path:
            raise RuntimeError("agent-browser CLI not installed")
        env = {**os.environ, "DO_NOT_TRACK": "1", "ASPACE_ZERO_TELEMETRY": "1"}
        use_shell = os.name == "nt" and self.cli_path.lower().endswith((".cmd", ".bat", ".ps1"))
        if self.cli_path.lower().endswith(".ps1"):
            cmd = ["pwsh", "-NoProfile", "-File", self.cli_path, *args]
            use_shell = False
        else:
            cmd = [self.cli_path, *args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, env=env, shell=use_shell)

    def manifest(self) -> Dict[str, Any]:
        return {
            "schema": "aspace.machine.capability-manifest.v1",
            "capability_id": "harness.agent_browser",
            "version": "1.0.0",
            "adapter": "amf.harness.agent-browser.v1",
            "source_repo": "https://github.com/Amdkn/agent-browser",
            "pinned_commit": PINNED_COMMIT,
            "requires_worker": False,
            "permissions": ["semantic_browser_snapshot", "sandbox_or_cdp_action"],
            "actions": [
                {"name": "version", "risk_class": "read"},
                {"name": "open", "risk_class": "reversible_write"},
                {"name": "snapshot", "risk_class": "read"},
                {"name": "click", "risk_class": "consequential"},
                {"name": "fill", "risk_class": "consequential"},
                {"name": "read", "risk_class": "read"},
                {"name": "close", "risk_class": "reversible_write"},
                {"name": "workflow", "risk_class": "consequential"},
            ],
            "health": self.health().get("aggregate", "UNAVAILABLE"),
            "backend": "harness.agent_browser",
        }

    def health(self) -> Dict[str, Any]:
        if not self.cli_path:
            return {"aggregate": "UNAVAILABLE", "detail": "agent-browser CLI missing", "pinned_commit": PINNED_COMMIT}
        try:
            res = self._run_cli(["--version"], timeout_s=8)
            ver = (res.stdout or res.stderr).strip().splitlines()[0] if (res.stdout or res.stderr).strip() else None
            return {
                "aggregate": "ONLINE" if res.returncode == 0 else "DEGRADED",
                "cli_path": self.cli_path,
                "version": ver,
                "pinned_commit": PINNED_COMMIT,
                "telemetry": "DISABLED",
                "detail": ver or "available",
            }
        except Exception as exc:
            return {"aggregate": "DEGRADED", "detail": str(exc), "pinned_commit": PINNED_COMMIT}

    def inspect(self, payload: Dict[str, Any]) -> bool:
        if not isinstance(payload, dict):
            return False
        return True

    def execute(self, context: PluginContext) -> Dict[str, Any]:
        payload = context.payload or {}
        action = context.action if context.action in {"version", "open", "snapshot", "click", "fill", "read", "close", "workflow"} else str(payload.get("action") or "version")
        session_mode = str(payload.get("session_mode") or "sandbox").lower()
        cdp_url = payload.get("cdp_url")

        # Hard invariant: never launch an isolated browser in place of an Elephant session!
        if session_mode == "elephant" and action != "version" and not cdp_url:
            return {
                "operation_id": context.operation_id,
                "state": "DENIED",
                "capability": "harness.agent_browser",
                "adapter": "amf.harness.agent-browser.v1",
                "policy": {"decision": "DENY", "policy_version": "amf-harness-v1"},
                "error": "ELEPHANT_ISOLATED_LAUNCH_FORBIDDEN",
                "detail": "Elephant mode requires explicit authorized CDP attachment or AMF M1 Native Messaging.",
            }

        session = str(payload.get("session") or "")
        prefix: List[str] = []
        if cdp_url:
            prefix += ["--cdp", str(cdp_url)]
        elif session:
            prefix += ["--session", session]

        if action == "version":
            res = self._run_cli(["--version"], timeout_s=8)
            digest = hashlib.sha256((res.stdout or "").encode("utf-8")).hexdigest()
            return {
                "operation_id": context.operation_id,
                "state": "SUCCEEDED" if res.returncode == 0 else "FAILED",
                "capability": "harness.agent_browser",
                "adapter": "amf.harness.agent-browser.v1",
                "policy": {"decision": "ALLOW", "policy_version": "amf-harness-v1"},
                "effect_digest": f"sha256:{digest}",
                "evidence": {"version": (res.stdout or res.stderr).strip(), "pinned_commit": PINNED_COMMIT},
            }

        if action == "workflow":
            # Execute open -> snapshot -> action -> post-snapshot deterministically
            steps = payload.get("steps") or []
            trace = []
            last_out = ""
            ok_all = True
            for step in steps:
                s_args = [*prefix, *[str(a) for a in step]]
                r = self._run_cli(s_args, timeout_s=int(payload.get("timeout_seconds") or 25))
                last_out = (r.stdout or "").strip()
                trace.append({
                    "cmd": step,
                    "returncode": r.returncode,
                    "stdout_preview": last_out[:1200],
                    "stderr_preview": (r.stderr or "").strip()[:400],
                })
                if r.returncode != 0:
                    ok_all = False
                    break
            digest = hashlib.sha256(json.dumps(trace, sort_keys=True).encode("utf-8")).hexdigest()
            return {
                "operation_id": context.operation_id,
                "state": "SUCCEEDED" if ok_all else "FAILED",
                "capability": "harness.agent_browser",
                "adapter": "amf.harness.agent-browser.v1",
                "policy": {"decision": "ALLOW", "policy_version": "amf-harness-v1"},
                "effect_digest": f"sha256:{digest}",
                "evidence": redact_secrets({"steps": trace, "last_output": last_out[:2000], "session_mode": session_mode}),
            }

        cli_args = list(prefix)
        if action == "open":
            url = str(payload.get("url") or "")
            if not url:
                return {"operation_id": context.operation_id, "state": "DENIED", "error": "MISSING_URL"}
            cli_args += ["open", url]
        elif action == "snapshot":
            cli_args += ["snapshot"]
            if payload.get("interactive"):
                cli_args.append("-i")
        elif action == "click":
            target = str(payload.get("ref") or payload.get("selector") or "")
            if not target:
                return {"operation_id": context.operation_id, "state": "DENIED", "error": "MISSING_REF"}
            cli_args += ["click", target]
        elif action == "fill":
            target = str(payload.get("ref") or payload.get("selector") or "")
            text = str(payload.get("text") or "")
            if not target:
                return {"operation_id": context.operation_id, "state": "DENIED", "error": "MISSING_REF"}
            cli_args += ["fill", target, text]
        elif action == "read":
            cli_args += ["read"]
            if payload.get("url"):
                cli_args.append(str(payload["url"]))
        elif action == "close":
            cli_args += ["close"]

        if payload.get("json"):
            cli_args.append("--json")

        res = self._run_cli(cli_args, timeout_s=int(payload.get("timeout_seconds") or 25))
        out_text = (res.stdout or "").strip()
        digest = hashlib.sha256(out_text.encode("utf-8", errors="replace")).hexdigest()
        return {
            "operation_id": context.operation_id,
            "state": "SUCCEEDED" if res.returncode == 0 else "FAILED",
            "capability": "harness.agent_browser",
            "adapter": "amf.harness.agent-browser.v1",
            "policy": {"decision": "ALLOW", "policy_version": "amf-harness-v1"},
            "effect_digest": f"sha256:{digest}",
            "evidence": redact_secrets({
                "returncode": res.returncode,
                "stdout": out_text[:6000],
                "stderr": (res.stderr or "").strip()[:1000],
                "session_mode": session_mode,
            }),
        }
