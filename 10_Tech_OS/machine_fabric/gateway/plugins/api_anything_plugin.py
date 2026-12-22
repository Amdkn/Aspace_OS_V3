"""AMF Harness Plugin: api-anything (Adaptive API Harness — Sovereign Private Catalog).

Assimilates primitives from Amdkn/api-anything @ 3372d36560ad409a2997d201f2b60f9314f3fdc6:
- Discovery, parametrization, versioning & contract repair
- Strictly private local SQLite catalog (~/.aspace/api-catalog/contracts.sqlite3)
- Zero external sharing, zero telemetry, zero credential capture
- Hard denylist forbidding private web APIs of ChatGPT, OpenAI, Claude, Anthropic, Gemini
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from plugin_sdk import GatewayPlugin, PluginContext, redact_secrets

PINNED_COMMIT = "3372d36560ad409a2997d201f2b60f9314f3fdc6"
DEFAULT_CATALOG_DB = Path(os.environ.get("ASPACE_API_CATALOG_DB", str(Path.home() / ".aspace" / "api-catalog" / "contracts.sqlite3")))

DENYLIST_DOMAINS = (
    "chatgpt.com",
    "openai.com",
    "claude.ai",
    "anthropic.com",
    "gemini.google.com",
)
STRIPPED_HEADERS = {"authorization", "cookie", "set-cookie", "x-api-key", "proxy-authorization"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_denylisted(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in DENYLIST_DOMAINS)


def _http_json(url: str, method: str = "GET", headers: Dict[str, str] | None = None, body: Any = None, timeout_s: float = 8.0) -> tuple[int, Any]:
    safe_headers = {k: v for k, v in (headers or {}).items() if k.lower() not in STRIPPED_HEADERS}
    req = Request(url, method=method, headers=safe_headers)
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        req.add_header("Content-Type", "application/json")
        req.data = raw
    try:
        with urlopen(req, timeout=timeout_s) as resp:
            txt = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(txt) if txt.strip() else {}
    except HTTPError as exc:
        txt = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(txt)
        except Exception:
            parsed = {"raw": txt[:500]}
        return exc.code, parsed
    except URLError as exc:
        return 0, {"error": str(exc.reason)}


class ApiAnythingPlugin(GatewayPlugin):
    """Adaptive API Harness with sovereign private contract catalog and repair loop."""

    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path) if db_path else DEFAULT_CATALOG_DB
        self._init_db()

    def _con(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(self.db_path, timeout=10)
        c.row_factory = sqlite3.Row
        c.execute("pragma journal_mode=WAL")
        return c

    def _init_db(self) -> None:
        with self._con() as c:
            c.executescript("""
            create table if not exists api_contracts(
              contract_id text not null,
              version integer not null,
              base_url text not null,
              path text not null,
              method text not null,
              expected_fields_json text not null,
              field_map_json text not null,
              verified integer not null default 0,
              created_at text not null,
              sha256 text not null,
              primary key(contract_id, version)
            );
            create table if not exists contract_repairs(
              repair_id integer primary key autoincrement,
              contract_id text not null,
              from_version integer not null,
              to_version integer not null,
              error_class text not null,
              reason text not null,
              validated integer not null default 0,
              created_at text not null
            );
            """)

    def manifest(self) -> Dict[str, Any]:
        return {
            "schema": "aspace.machine.capability-manifest.v1",
            "capability_id": "harness.api_anything",
            "version": "1.0.0",
            "adapter": "amf.harness.api-anything.v1",
            "source_repo": "https://github.com/Amdkn/api-anything",
            "pinned_commit": PINNED_COMMIT,
            "requires_worker": False,
            "permissions": ["private_api_catalog", "authorized_http_only"],
            "actions": [
                {"name": "register_contract", "risk_class": "reversible_write"},
                {"name": "list_contracts", "risk_class": "read"},
                {"name": "execute_contract", "risk_class": "consequential"},
                {"name": "repair_contract", "risk_class": "reversible_write"},
            ],
            "health": self.health().get("aggregate", "ONLINE"),
            "backend": "harness.api_anything",
            "external_sharing": False,
            "telemetry": False,
        }

    def health(self) -> Dict[str, Any]:
        with self._con() as c:
            count = c.execute("select count(*) as n from api_contracts").fetchone()["n"]
        return {
            "aggregate": "ONLINE",
            "catalog_db": str(self.db_path),
            "contracts_count": count,
            "external_sharing": False,
            "telemetry": False,
            "credential_capture": False,
            "pinned_commit": PINNED_COMMIT,
            "detail": "Private sovereign API catalog online",
        }

    def register_contract(
        self,
        contract_id: str,
        base_url: str,
        path: str,
        method: str = "GET",
        expected_fields: List[str] | None = None,
        field_map: Dict[str, str] | None = None,
        verified: bool = False,
    ) -> Dict[str, Any]:
        full_url = base_url.rstrip("/") + "/" + path.lstrip("/")
        if _is_denylisted(full_url):
            return {"ok": False, "state": "DENIED", "error": "DENYLISTED_PRIVATE_SERVICE_API", "url": full_url}
        fields = list(expected_fields or [])
        fmap = dict(field_map or {})
        with self._con() as c:
            row = c.execute("select coalesce(max(version), 0) as v from api_contracts where contract_id=?", (contract_id,)).fetchone()
            ver = int(row["v"]) + 1
            body = {
                "contract_id": contract_id,
                "version": ver,
                "base_url": base_url.rstrip("/"),
                "path": path,
                "method": method.upper(),
                "expected_fields": fields,
                "field_map": fmap,
            }
            digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
            c.execute(
                "insert into api_contracts values(?,?,?,?,?,?,?,?,?,?)",
                (contract_id, ver, body["base_url"], path, body["method"], json.dumps(fields), json.dumps(fmap), 1 if verified else 0, _now_iso(), digest),
            )
        return {"ok": True, "contract": body, "sha256": digest, "verified": verified}

    def _latest_contract(self, contract_id: str) -> Dict[str, Any] | None:
        with self._con() as c:
            row = c.execute(
                "select * from api_contracts where contract_id=? order by version desc limit 1",
                (contract_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "contract_id": row["contract_id"],
                "version": int(row["version"]),
                "base_url": row["base_url"],
                "path": row["path"],
                "method": row["method"],
                "expected_fields": json.loads(row["expected_fields_json"]),
                "field_map": json.loads(row["field_map_json"]),
                "verified": bool(row["verified"]),
                "sha256": row["sha256"],
            }

    def classify_drift(self, status: int, data: Any, expected_fields: List[str]) -> str | None:
        if status in (401, 403):
            return "AUTH_DENIED"
        if status in (404, 410, 301, 308):
            return "ENDPOINT_MOVED"
        if status == 0 or status >= 500:
            return "TRANSPORT_ERROR"
        if status >= 400:
            return "CONTRACT_REJECTED"
        if expected_fields:
            sample = data.get("items", [{}])[0] if isinstance(data, dict) and isinstance(data.get("items"), list) and data.get("items") else (data[0] if isinstance(data, list) and data else data)
            if isinstance(sample, dict):
                missing = [f for f in expected_fields if f not in sample]
                if missing:
                    return "SCHEMA_DRIFT"
        return None

    def _apply_field_map(self, data: Any, field_map: Dict[str, str]) -> Any:
        if not field_map:
            return data
        def remap(obj: Any) -> Any:
            if isinstance(obj, dict):
                out = dict(obj)
                for target_key, source_key in field_map.items():
                    if source_key in obj and target_key not in obj:
                        out[target_key] = obj[source_key]
                return out
            return obj
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return {**data, "items": [remap(x) for x in data["items"]]}
        if isinstance(data, list):
            return [remap(x) for x in data]
        return remap(data)

    def execute_contract(self, contract_id: str, headers: Dict[str, str] | None = None, body: Any = None) -> Dict[str, Any]:
        contract = self._latest_contract(contract_id)
        if not contract:
            return {"ok": False, "state": "FAILED", "error_class": "UNKNOWN_CONTRACT", "contract_id": contract_id}
        url = contract["base_url"].rstrip("/") + "/" + contract["path"].lstrip("/")
        if _is_denylisted(url):
            return {"ok": False, "state": "DENIED", "error_class": "DENYLISTED_PRIVATE_SERVICE_API", "url": url}
        status, raw = _http_json(url, contract["method"], headers=headers, body=body)
        mapped = self._apply_field_map(raw, contract["field_map"])
        err_class = self.classify_drift(status, mapped, contract["expected_fields"])
        if err_class:
            return {
                "ok": False,
                "state": "DENIED" if err_class == "AUTH_DENIED" else "FAILED",
                "error_class": err_class,
                "http_status": status,
                "contract_version": contract["version"],
                "url": url,
                "response": redact_secrets(raw),
            }
        digest = hashlib.sha256(json.dumps(mapped, sort_keys=True).encode("utf-8")).hexdigest()
        return {
            "ok": True,
            "state": "SUCCEEDED",
            "contract_id": contract_id,
            "contract_version": contract["version"],
            "http_status": status,
            "effect_digest": f"sha256:{digest}",
            "data": redact_secrets(mapped),
        }

    def repair_contract(self, contract_id: str, openapi_path: str = "/openapi.json", error_class: str = "SCHEMA_DRIFT") -> Dict[str, Any]:
        """Discovers the current authorized OpenAPI spec, proposes & validates v+1 before promotion."""
        cur = self._latest_contract(contract_id)
        if not cur:
            return {"ok": False, "state": "FAILED", "error": "UNKNOWN_CONTRACT"}
        spec_url = cur["base_url"].rstrip("/") + "/" + openapi_path.lstrip("/")
        if _is_denylisted(spec_url):
            return {"ok": False, "state": "DENIED", "error": "DENYLISTED_PRIVATE_SERVICE_API"}
        status, spec = _http_json(spec_url, "GET")
        if status != 200 or not isinstance(spec, dict) or "paths" not in spec:
            return {"ok": False, "state": "FAILED", "error": "OPENAPI_DISCOVERY_FAILED", "http_status": status}
        paths = spec["paths"]
        candidate_path = None
        candidate_fields: List[str] = []
        for p, meta in paths.items():
            if cur["method"].lower() in meta or "get" in meta:
                op_meta = meta.get(cur["method"].lower()) or meta.get("get") or {}
                props = (
                    op_meta.get("responses", {})
                    .get("200", {})
                    .get("content", {})
                    .get("application/json", {})
                    .get("schema", {})
                    .get("properties", {})
                )
                item_props = props.get("items", {}).get("items", {}).get("properties", {}) if "items" in props else props
                candidate_path = p
                candidate_fields = list(item_props.keys())
                break
        if not candidate_path:
            return {"ok": False, "state": "FAILED", "error": "NO_COMPATIBLE_ENDPOINT_FOUND"}

        # Infer field rename mapping for missing expected fields (e.g., name -> title)
        fmap: Dict[str, str] = {}
        for exp in cur["expected_fields"]:
            if exp not in candidate_fields:
                for cand in candidate_fields:
                    if cand not in cur["expected_fields"] and cand not in fmap.values():
                        fmap[exp] = cand
                        break

        # Validate candidate before promoting it into the private catalog!
        probe_url = cur["base_url"].rstrip("/") + "/" + candidate_path.lstrip("/")
        p_status, p_raw = _http_json(probe_url, cur["method"])
        p_mapped = self._apply_field_map(p_raw, fmap)
        p_err = self.classify_drift(p_status, p_mapped, cur["expected_fields"])
        if p_err:
            return {"ok": False, "state": "FAILED", "error": "REPAIR_VALIDATION_FAILED", "error_class": p_err, "candidate_path": candidate_path}

        reg = self.register_contract(
            contract_id=contract_id,
            base_url=cur["base_url"],
            path=candidate_path,
            method=cur["method"],
            expected_fields=cur["expected_fields"],
            field_map=fmap,
            verified=True,
        )
        with self._con() as c:
            c.execute(
                "insert into contract_repairs(contract_id, from_version, to_version, error_class, reason, validated, created_at) values(?,?,?,?,?,?,?)",
                (contract_id, cur["version"], reg["contract"]["version"], error_class, f"path={cur['path']}->{candidate_path};map={fmap}", 1, _now_iso()),
            )
        return {
            "ok": True,
            "state": "SUCCEEDED",
            "repaired_from_version": cur["version"],
            "repaired_to_version": reg["contract"]["version"],
            "new_path": candidate_path,
            "field_map": fmap,
            "sha256": reg["sha256"],
            "validated": True,
            "replay_preview": redact_secrets(p_mapped),
        }

    def execute(self, context: PluginContext) -> Dict[str, Any]:
        payload = context.payload or {}
        action = context.action if context.action in {"register_contract", "list_contracts", "execute_contract", "repair_contract"} else str(payload.get("action") or "list_contracts")

        if action == "list_contracts":
            with self._con() as c:
                rows = c.execute("select contract_id, version, base_url, path, method, verified, sha256 from api_contracts order by contract_id, version desc").fetchall()
            return {
                "operation_id": context.operation_id,
                "state": "SUCCEEDED",
                "capability": "harness.api_anything",
                "adapter": "amf.harness.api-anything.v1",
                "evidence": {"contracts": [dict(r) for r in rows], "external_sharing": False, "telemetry": False},
            }

        if action == "register_contract":
            res = self.register_contract(
                contract_id=str(payload["contract_id"]),
                base_url=str(payload["base_url"]),
                path=str(payload["path"]),
                method=str(payload.get("method") or "GET"),
                expected_fields=payload.get("expected_fields") or [],
                field_map=payload.get("field_map") or {},
                verified=bool(payload.get("verified")),
            )
            return {
                "operation_id": context.operation_id,
                "state": "SUCCEEDED" if res.get("ok") else res.get("state", "FAILED"),
                "capability": "harness.api_anything",
                "adapter": "amf.harness.api-anything.v1",
                "policy": {"decision": "DENY" if res.get("state") == "DENIED" else "ALLOW", "policy_version": "amf-harness-v1"},
                "evidence": redact_secrets(res),
            }

        if action == "repair_contract":
            res = self.repair_contract(
                contract_id=str(payload["contract_id"]),
                openapi_path=str(payload.get("openapi_path") or "/openapi.json"),
                error_class=str(payload.get("error_class") or "SCHEMA_DRIFT"),
            )
            return {
                "operation_id": context.operation_id,
                "state": "SUCCEEDED" if res.get("ok") else res.get("state", "FAILED"),
                "capability": "harness.api_anything",
                "adapter": "amf.harness.api-anything.v1",
                "policy": {"decision": "DENY" if res.get("state") == "DENIED" else "ALLOW", "policy_version": "amf-harness-v1"},
                "effect_digest": f"sha256:{res['sha256']}" if res.get("sha256") else None,
                "evidence": redact_secrets(res),
            }

        # execute_contract
        res = self.execute_contract(
            contract_id=str(payload["contract_id"]),
            headers=payload.get("headers"),
            body=payload.get("body"),
        )
        return {
            "operation_id": context.operation_id,
            "state": res.get("state", "FAILED"),
            "capability": "harness.api_anything",
            "adapter": "amf.harness.api-anything.v1",
            "policy": {"decision": "DENY" if res.get("state") == "DENIED" else "ALLOW", "policy_version": "amf-harness-v1"},
            "effect_digest": res.get("effect_digest"),
            "evidence": redact_secrets(res),
        }
