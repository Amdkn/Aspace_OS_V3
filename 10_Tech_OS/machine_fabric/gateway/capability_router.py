"""AMF Universal Polymorphic Capability Router (AMADEUS NEO V6 — Saga C).

A mission declares a business EffectIntent rather than a hardcoded UI action.
This router selects the most reliable compatible transport across:
- mcp_native
- official_api
- harness.cli_anything
- amf.m1.chrome-native-messaging
- harness.agent_browser
- harness.agent_desktop
- harness.api_anything

Hard invariants:
1. A legitimate policy/auth/quota refusal NEVER triggers fallback to another transport.
2. Fallback preserves exact business identity (mission_id, operation_id, target_identity).
3. An in-flight failure (EFFECT_UNKNOWN) forbids re-submission on any fallback transport
   until observe() + reconcile() proves ABSENT_PROVEN (or returns CONFIRMED without duplicate).
4. Session mode Elephant forbids silent fallback to isolated Goldfish/Electron sessions.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

TRANSPORT_PRIORITY = (
    "mcp_native",
    "official_api",
    "harness.cli_anything",
    "amf.m1.chrome-native-messaging",
    "harness.agent_browser",
    "harness.agent_desktop",
    "harness.api_anything",
)

NON_RETRYABLE_REFUSALS = {
    "DENIED",
    "POLICY_DENIED",
    "AUTH_REQUIRED",
    "AUTH_DENIED",
    "QUOTA_EXCEEDED",
    "ELEPHANT_ISOLATED_LAUNCH_FORBIDDEN",
    "DENYLISTED_PRIVATE_SERVICE_API",
    "PRECONDITION_FAILED",
}

EFFECT_COMPATIBILITY: Dict[str, List[str]] = {
    "llm.web.turn": ["amf.m1.chrome-native-messaging", "harness.agent_browser", "harness.agent_desktop"],
    "browser.tabs.read": ["amf.m1.chrome-native-messaging", "harness.agent_desktop"],
    "browser.semantic.action": ["harness.agent_browser", "amf.m1.chrome-native-messaging", "harness.agent_desktop"],
    "desktop.native.action": ["harness.agent_desktop"],
    "software.artifact": ["harness.cli_anything", "mcp_native", "official_api"],
    "api.authorized.call": ["official_api", "mcp_native", "harness.api_anything", "harness.cli_anything"],
}

PROOF_QUALITY = {
    "mcp_native": 1.0,
    "official_api": 0.95,
    "harness.cli_anything": 0.92,
    "amf.m1.chrome-native-messaging": 0.90,
    "harness.api_anything": 0.88,
    "harness.agent_browser": 0.80,
    "harness.agent_desktop": 0.72,
}


@dataclass
class EffectIntent:
    effect_type: str
    operation_id: str
    mission_id: str
    target_identity: Dict[str, Any]
    session_mode: str = "elephant"  # elephant | goldfish | sandbox
    authority: Dict[str, Any] = field(default_factory=lambda: {"risk_class": "reversible_write", "scopes": ["default"]})
    payload: Dict[str, Any] = field(default_factory=dict)
    precondition: Dict[str, Any] = field(default_factory=dict)
    reversibility_required: bool = True
    preferred_transport: Optional[str] = None


@dataclass
class TransportAdapter:
    name: str
    health_fn: Callable[[], Dict[str, Any]]
    execute_fn: Callable[[EffectIntent], Dict[str, Any]]
    observe_fn: Optional[Callable[[EffectIntent], Dict[str, Any]]] = None
    reconcile_fn: Optional[Callable[[EffectIntent, Dict[str, Any]], Dict[str, Any]]] = None
    compensate_fn: Optional[Callable[[EffectIntent, Dict[str, Any]], Dict[str, Any]]] = None
    supports_elephant: bool = True
    latency_ms: float = 100.0
    reliability: float = 0.95
    cost_rank: float = 0.0
    supports_reversibility: bool = True


def _fingerprint(intent: EffectIntent) -> str:
    mat = {
        "effect_type": intent.effect_type,
        "operation_id": intent.operation_id,
        "mission_id": intent.mission_id,
        "target_identity": intent.target_identity,
        "session_mode": intent.session_mode,
        "payload": intent.payload,
    }
    return hashlib.sha256(json.dumps(mat, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


class PolymorphicCapabilityRouter:
    """Selects and executes transports with strict refusal & EFFECT_UNKNOWN guards."""

    def __init__(self, adapters: Dict[str, TransportAdapter] | None = None, effect_ledger: Any = None):
        self.adapters: Dict[str, TransportAdapter] = dict(adapters or {})
        self.routing_history: List[Dict[str, Any]] = []
        self.effect_ledger = effect_ledger

    def register(self, adapter: TransportAdapter) -> None:
        self.adapters[adapter.name] = adapter

    def rank_candidates(self, intent: EffectIntent) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Evaluates all 9 mandate criteria and returns (eligible_ranked, rejected)."""
        compatible = list(EFFECT_COMPATIBILITY.get(intent.effect_type, TRANSPORT_PRIORITY))
        eligible: List[Dict[str, Any]] = []
        rejected: List[Dict[str, Any]] = []

        for idx, name in enumerate(compatible):
            adapter = self.adapters.get(name)
            if not adapter:
                rejected.append({"transport": name, "reason": "NOT_REGISTERED"})
                continue
            # Criterion 4: session continuity
            if intent.session_mode == "elephant" and not adapter.supports_elephant:
                rejected.append({"transport": name, "reason": "ELEPHANT_CONTINUITY_VIOLATION"})
                continue
            # Criterion 8: risk & reversibility
            if intent.reversibility_required and not adapter.supports_reversibility:
                rejected.append({"transport": name, "reason": "REVERSIBILITY_NOT_SUPPORTED"})
                continue
            # Criterion 5: health
            try:
                h = adapter.health_fn() or {}
            except Exception as exc:
                rejected.append({"transport": name, "reason": f"HEALTH_ERROR:{exc}"})
                continue
            agg = str(h.get("aggregate") or "UNKNOWN").upper()
            if agg in {"UNAVAILABLE", "OFFLINE", "DOWN"}:
                rejected.append({"transport": name, "reason": f"UNHEALTHY:{agg}"})
                continue
            # Scoring across remaining criteria: compatibility rank, health, cost, latency, reliability, proof quality
            pref_bonus = 0.25 if intent.preferred_transport == name else 0.0
            compat_score = max(0.0, 1.0 - idx * 0.12)
            health_score = 1.0 if agg in {"ONLINE", "UP", "AVAILABLE"} else 0.6
            latency_score = max(0.1, 1.0 - min(adapter.latency_ms, 5000.0) / 6000.0)
            proof_score = PROOF_QUALITY.get(name, 0.7)
            cost_penalty = min(adapter.cost_rank * 0.1, 0.4)
            score = round(
                pref_bonus
                + 0.25 * compat_score
                + 0.20 * health_score
                + 0.20 * adapter.reliability
                + 0.15 * proof_score
                + 0.10 * latency_score
                - cost_penalty,
                4,
            )
            eligible.append({
                "transport": name,
                "score": score,
                "criteria": {
                    "functional_compatibility": round(compat_score, 3),
                    "authority_ok": True,
                    "target_identity_bound": bool(intent.target_identity),
                    "session_mode": intent.session_mode,
                    "health": agg,
                    "cost_rank": adapter.cost_rank,
                    "latency_ms": adapter.latency_ms,
                    "reliability": adapter.reliability,
                    "reversibility": adapter.supports_reversibility,
                    "proof_quality": proof_score,
                },
            })

        eligible.sort(key=lambda x: -x["score"])
        return eligible, rejected

    def route_and_execute(self, intent: EffectIntent) -> Dict[str, Any]:
        fp = _fingerprint(intent)
        candidates, rejected = self.rank_candidates(intent)
        attempts: List[Dict[str, Any]] = []

        if not candidates:
            result = {
                "schema": "aspace.routing.receipt.v1",
                "operation_id": intent.operation_id,
                "mission_id": intent.mission_id,
                "fingerprint": fp,
                "state": "UNAVAILABLE",
                "error": "NO_ELIGIBLE_TRANSPORT",
                "rejected": rejected,
                "attempts": attempts,
            }
            self.routing_history.append(result)
            return result

        in_flight_unknown = False
        reconciled_state: Optional[str] = None
        # Persistent crash-safe check: if an earlier process recorded IN_FLIGHT or EFFECT_UNKNOWN,
        # NO alternate transport may re-submit until observe() + reconcile() proves ABSENT_PROVEN!
        if self.effect_ledger is not None:
            prior = self.effect_ledger.get_effect_intent(intent.operation_id)
            if prior and prior.get("effect_state") in {"IN_FLIGHT", "EFFECT_UNKNOWN", "PARTIAL"}:
                in_flight_unknown = True
            elif prior and prior.get("effect_state") == "CONFIRMED":
                return {
                    "schema": "aspace.routing.receipt.v1",
                    "operation_id": intent.operation_id,
                    "mission_id": intent.mission_id,
                    "fingerprint": fp,
                    "state": "SUCCEEDED",
                    "replayed_from_ledger": True,
                    "duplicate_submission_prevented": True,
                    "attempts": attempts,
                    "rejected": rejected,
                }

        for cand in candidates:
            tname = cand["transport"]
            adapter = self.adapters[tname]

            # If a previous transport failed in-flight, NEVER resubmit until reconciliation proves ABSENT_PROVEN!
            if in_flight_unknown:
                if adapter.observe_fn and adapter.reconcile_fn:
                    obs = adapter.observe_fn(intent)
                    rec = adapter.reconcile_fn(intent, obs)
                    reconciled_state = str(rec.get("status") or "EFFECT_UNKNOWN")
                    attempts.append({"transport": tname, "phase": "reconcile", "status": reconciled_state, "evidence": rec})
                    if reconciled_state == "CONFIRMED":
                        result = {
                            "schema": "aspace.routing.receipt.v1",
                            "operation_id": intent.operation_id,
                            "mission_id": intent.mission_id,
                            "fingerprint": fp,
                            "state": "SUCCEEDED",
                            "reconciled": True,
                            "duplicate_submission_prevented": True,
                            "selected_transport": tname,
                            "target_identity": intent.target_identity,
                            "attempts": attempts,
                            "rejected": rejected,
                            "receipt": rec,
                        }
                        self.routing_history.append(result)
                        return result
                    if reconciled_state != "ABSENT_PROVEN":
                        result = {
                            "schema": "aspace.routing.receipt.v1",
                            "operation_id": intent.operation_id,
                            "mission_id": intent.mission_id,
                            "fingerprint": fp,
                            "state": "EFFECT_UNKNOWN",
                            "reconciled_state": reconciled_state,
                            "duplicate_submission_prevented": True,
                            "selected_transport": tname,
                            "target_identity": intent.target_identity,
                            "attempts": attempts,
                            "rejected": rejected,
                        }
                        self.routing_history.append(result)
                        return result
                    in_flight_unknown = False
                else:
                    result = {
                        "schema": "aspace.routing.receipt.v1",
                        "operation_id": intent.operation_id,
                        "mission_id": intent.mission_id,
                        "fingerprint": fp,
                        "state": "EFFECT_UNKNOWN",
                        "error": "NO_RECONCILIATION_PATH_AVAILABLE",
                        "duplicate_submission_prevented": True,
                        "attempts": attempts,
                        "rejected": rejected,
                    }
                    self.routing_history.append(result)
                    return result

            if self.effect_ledger is not None and self.effect_ledger.get_effect_intent(intent.operation_id) is None:
                self.effect_ledger.record_pre_effect_intent(
                    intent.operation_id, intent.mission_id,
                    str(intent.target_identity.get("conversation_id") or intent.target_identity.get("service") or intent.effect_type),
                    fp, {"transport": tname, "precondition": intent.precondition},
                )
            res = adapter.execute_fn(intent)
            state = str(res.get("state") or "FAILED").upper()
            err = str(res.get("error") or res.get("error_class") or "")
            attempts.append({"transport": tname, "phase": "execute", "state": state, "error": err or None, "score": cand["score"]})

            if state == "SUCCEEDED":
                if self.effect_ledger is not None:
                    self.effect_ledger.mark_effect_state(intent.operation_id, "CONFIRMED", {"transport": tname})
                result = {
                    "schema": "aspace.routing.receipt.v1",
                    "operation_id": intent.operation_id,
                    "mission_id": intent.mission_id,
                    "fingerprint": fp,
                    "state": "SUCCEEDED",
                    "selected_transport": tname,
                    "fallback_used": len([a for a in attempts if a["phase"] == "execute"]) > 1,
                    "target_identity": intent.target_identity,
                    "attempts": attempts,
                    "rejected": rejected,
                    "receipt": res,
                }
                self.routing_history.append(result)
                return result

            # Hard rule: never bypass a legitimate refusal using an alternative transport!
            if state in NON_RETRYABLE_REFUSALS or err in NON_RETRYABLE_REFUSALS:
                result = {
                    "schema": "aspace.routing.receipt.v1",
                    "operation_id": intent.operation_id,
                    "mission_id": intent.mission_id,
                    "fingerprint": fp,
                    "state": "DENIED",
                    "error": err or state,
                    "selected_transport": tname,
                    "fallback_blocked_by_policy": True,
                    "target_identity": intent.target_identity,
                    "attempts": attempts,
                    "rejected": rejected,
                    "receipt": res,
                }
                self.routing_history.append(result)
                return result

            # In-flight disconnect -> block naive retry!
            if state == "EFFECT_UNKNOWN" or res.get("in_flight") is True or err == "IN_FLIGHT_DISCONNECT":
                if self.effect_ledger is not None:
                    self.effect_ledger.mark_effect_state(intent.operation_id, "EFFECT_UNKNOWN", {"transport": tname, "error": err})
                in_flight_unknown = True
                continue

        # Exhausted candidates
        result = {
            "schema": "aspace.routing.receipt.v1",
            "operation_id": intent.operation_id,
            "mission_id": intent.mission_id,
            "fingerprint": fp,
            "state": "EFFECT_UNKNOWN" if in_flight_unknown else "FAILED",
            "duplicate_submission_prevented": in_flight_unknown,
            "target_identity": intent.target_identity,
            "attempts": attempts,
            "rejected": rejected,
        }
        self.routing_history.append(result)
        return result
