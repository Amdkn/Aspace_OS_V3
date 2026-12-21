#!/usr/bin/env python3
from __future__ import annotations
import argparse, hashlib, json, sqlite3, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

SCHEMA_HEALTH = "aspace.machine.health.v1"
SCHEMA_RECEIPT = "aspace.machine.receipt.v1"
POLICY_VERSION = "amf-policy-v1"
LEASE_TTL = 2.0
TABS_FRESH_SECONDS = 15.0
SUPPORTED_ACTIONS = {
    "browser.tabs.read",
    "browser.tabs.open",
    "browser.dom.observe",
    "browser.dom.action",
}
ALLOWED_OPEN_SCHEMES = {"https", "http"}

def now(): return time.time()
def iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()
def canon(v): return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
def sha(v): return hashlib.sha256(v.encode("utf-8")).hexdigest()

def _origin_of(url: str) -> str:
    try:
        p = urlparse(url or "")
        if p.scheme and p.netloc:
            return f"{p.scheme}://{p.netloc}".lower()
    except Exception:
        pass
    return ""

def _normalize_tab(t: dict) -> dict:
    url = str(t.get("url") or "")
    return {
        "id": t.get("id"),
        "tab_id": t.get("id"),
        "windowId": t.get("windowId"),
        "window_id": t.get("windowId"),
        "url": url,
        "origin": _origin_of(url),
        "title": str(t.get("title") or ""),
        "active": bool(t.get("active")),
        "profile_hint": t.get("profile_hint") or "A0-Default-Elephant",
    }

def _precondition_error(pre: dict, target_tab: dict | None) -> str | None:
    if not pre:
        return None
    if target_tab is None:
        return "TARGET_TAB_NOT_FOUND"
    exp_origin = pre.get("expected_origin")
    if exp_origin and _origin_of(target_tab.get("url") or "") != _origin_of(str(exp_origin)):
        return f"ORIGIN_MISMATCH:expected={_origin_of(str(exp_origin))},actual={_origin_of(target_tab.get('url') or '')}"
    exp_prefix = pre.get("expected_path_prefix")
    if exp_prefix:
        actual_path = urlparse(target_tab.get("url") or "").path
        if not actual_path.startswith(str(exp_prefix)):
            return f"PATH_MISMATCH:expected_prefix={exp_prefix},actual={actual_path}"
    exp_win = pre.get("expected_window_id")
    if exp_win is not None and target_tab.get("windowId") is not None:
        if int(target_tab["windowId"]) != int(exp_win):
            return f"WINDOW_MISMATCH:expected={exp_win},actual={target_tab['windowId']}"
    return None

class Store:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._init()

    def con(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        c.execute("pragma journal_mode=WAL")
        c.execute("pragma synchronous=FULL")
        c.execute("pragma busy_timeout=5000")
        return c

    def _init(self):
        c = self.con()
        try:
            c.executescript("""
            create table if not exists meta(key text primary key, value text not null);
            create table if not exists worker(
              worker_id text primary key, session_id text not null, fence integer not null,
              lease_id text not null, lease_expires real not null, capabilities text not null,
              registered_at text not null, heartbeat_at text not null);
            create table if not exists browser_operation(
              operation_id text primary key, fingerprint text not null, state text not null,
              fence integer not null, action text not null, request_json text not null,
              receipt_json text, claimed_at text not null, finished_at text);
            create table if not exists browser_tabs(
              worker_id text primary key, fence integer not null, tabs_json text not null,
              updated_at text not null, updated_epoch real not null);
            """)
            c.commit()
        finally:
            c.close()

    def next_fence(self):
        with self.lock:
            c = self.con()
            try:
                r = c.execute("select value from meta where key='fence'").fetchone()
                n = int(r["value"]) + 1 if r else 1
                c.execute(
                    "insert into meta(key,value) values('fence',?) "
                    "on conflict(key) do update set value=excluded.value",
                    (str(n),),
                )
                c.commit()
                return n
            finally:
                c.close()

    def register(self, worker_id, session_id, capabilities):
        fence = self.next_fence()
        lease_id = "lease-" + uuid.uuid4().hex[:16]
        t = now()
        ts = iso()
        c = self.con()
        try:
            c.execute(
                "insert or replace into worker values(?,?,?,?,?,?,?,?)",
                (worker_id, session_id, fence, lease_id, t + LEASE_TTL, canon(capabilities), ts, ts),
            )
            c.commit()
        finally:
            c.close()
        return {
            "worker_id": worker_id,
            "session_id": session_id,
            "fencing_token": fence,
            "lease_id": lease_id,
            "lease_ttl_seconds": LEASE_TTL,
        }

    def heartbeat(self, worker_id, fence):
        c = self.con()
        try:
            r = c.execute("select fence from worker where worker_id=?", (worker_id,)).fetchone()
            if not r or int(r["fence"]) != int(fence):
                return False
            c.execute(
                "update worker set lease_expires=?,heartbeat_at=? where worker_id=?",
                (now() + LEASE_TTL, iso(), worker_id),
            )
            c.commit()
            return True
        finally:
            c.close()

    def update_tabs(self, worker_id, fence, tabs):
        current = self.current_worker()
        if not current or current["worker_id"] != worker_id or int(current["fence"]) != int(fence):
            return 409, {"error": "STALE_WORKER", "ok": False}
        norm = [_normalize_tab(t) for t in (tabs or []) if isinstance(t, dict)]
        ts = iso()
        epoch = now()
        c = self.con()
        try:
            c.execute(
                "insert or replace into browser_tabs(worker_id, fence, tabs_json, updated_at, updated_epoch) "
                "values(?,?,?,?,?)",
                (worker_id, int(fence), canon(norm), ts, epoch),
            )
            c.commit()
        finally:
            c.close()
        return 200, {"ok": True, "tab_count": len(norm), "updated_at": ts, "fencing_token": int(fence)}

    def get_tabs(self, max_age_seconds: float = TABS_FRESH_SECONDS):
        w = self.current_worker()
        c = self.con()
        try:
            if w:
                r = c.execute("select * from browser_tabs where worker_id=?", (w["worker_id"],)).fetchone()
            else:
                r = c.execute("select * from browser_tabs order by fence desc limit 1").fetchone()
            if not r:
                return 200, {"ok": False, "fresh": False, "tabs": [], "reason": "NO_TABS_REPORTED"}
            age = max(0.0, now() - float(r["updated_epoch"]))
            fresh = bool(w) and age <= max_age_seconds
            return 200, {
                "ok": True,
                "fresh": fresh,
                "age_seconds": round(age, 3),
                "worker_id": r["worker_id"],
                "fencing_token": int(r["fence"]),
                "session_id": w["session_id"] if w else None,
                "updated_at": r["updated_at"],
                "tabs": json.loads(r["tabs_json"]),
            }
        finally:
            c.close()

    def get_receipt(self, operation_id: str):
        c = self.con()
        try:
            r = c.execute("select * from browser_operation where operation_id=?", (operation_id,)).fetchone()
            if not r:
                return 404, {"error": "UNKNOWN_OPERATION", "operation_id": operation_id}
            if r["receipt_json"]:
                return 200, json.loads(r["receipt_json"])
            return 200, {
                "schema": SCHEMA_RECEIPT,
                "operation_id": r["operation_id"],
                "fingerprint": r["fingerprint"],
                "state": r["state"],
                "capability": r["action"],
                "adapter": "amf.m1.chrome-native-messaging",
                "policy": {"decision": "ALLOW", "policy_version": POLICY_VERSION},
                "effect_digest": None,
                "fence": int(r["fence"]),
                "claimed_at": r["claimed_at"],
            }
        finally:
            c.close()

    def current_worker(self):
        c = self.con()
        try:
            r = c.execute("select * from worker where lease_expires>? order by fence desc limit 1", (now(),)).fetchone()
            return dict(r) if r else None
        finally:
            c.close()

    def latest_worker(self):
        c = self.con()
        try:
            r = c.execute("select * from worker order by fence desc limit 1").fetchone()
            return dict(r) if r else None
        finally:
            c.close()

    def _build_receipt(self, op, fp, state, capability, decision, evidence, current, extra=None):
        effect_digest = "sha256:" + sha(canon(evidence)) if evidence is not None else None
        ev_list = [canon(evidence)] if isinstance(evidence, dict) else list(evidence or [])
        if current:
            ev_list.extend([f"worker={current['worker_id']}", f"lease={current['lease_id']}", f"fence={current['fence']}"])
        receipt = {
            "schema": SCHEMA_RECEIPT,
            "operation_id": op,
            "fingerprint": fp,
            "state": state,
            "capability": capability,
            "adapter": "amf.m1.chrome-native-messaging",
            "policy": {"decision": decision, "policy_version": POLICY_VERSION},
            "effect_digest": effect_digest,
            "evidence": ev_list,
            "finished_at": iso(),
        }
        if extra:
            receipt.update(extra)
        return receipt

    def _store_terminal_receipt(self, op, fp, fence, action, msg, receipt):
        c = self.con()
        try:
            c.execute(
                "insert into browser_operation(operation_id,fingerprint,state,fence,action,request_json,receipt_json,claimed_at,finished_at) "
                "values(?,?,?,?,?,?,?,?,?) "
                "on conflict(operation_id) do update set state=excluded.state, receipt_json=excluded.receipt_json, finished_at=excluded.finished_at",
                (op, fp, receipt["state"], fence, action, canon(msg), canon(receipt), iso(), receipt["finished_at"]),
            )
            c.commit()
        finally:
            c.close()

    def execute_op(self, msg):
        op = msg["operation_id"]
        fp = msg["fingerprint"]
        action = msg.get("action") or msg.get("capability") or "browser.dom.action"
        if action not in SUPPORTED_ACTIONS:
            # Back-compat: if payload is a DOM action called with generic action name
            if msg.get("capability") in SUPPORTED_ACTIONS:
                action = msg["capability"]
            elif action in {"click", "type", "set_text", "insert_input", "press_enter", "submit_composer", "dom_action"}:
                action = "browser.dom.action"
            elif action in {"observe", "read_dom"}:
                action = "browser.dom.observe"
            elif action in {"open_tab", "open"}:
                action = "browser.tabs.open"
            elif action in {"list_tabs", "tabs_read", "read"} and msg.get("capability") == "browser.tabs.read":
                action = "browser.tabs.read"
            else:
                receipt = self._build_receipt(op, fp, "DENIED", action, "DENY", {"error": "UNSUPPORTED_BROWSER_ACTION", "action": action}, None)
                return 400, receipt

        # Check replay first (even if worker changed)
        c = self.con()
        try:
            r = c.execute("select * from browser_operation where operation_id=?", (op,)).fetchone()
            if r:
                if r["fingerprint"] != fp:
                    return 409, {"error": "OPERATION_ID_FINGERPRINT_CONFLICT"}
                if r["receipt_json"]:
                    rep = json.loads(r["receipt_json"])
                    rep["replayed"] = True
                    return 200, rep
        finally:
            c.close()

        current = self.current_worker()
        if not current:
            return 503, {"error": "NO_WORKER", "state": "UNAVAILABLE"}
        fence = int(current["fence"])

        # Fast-path read for browser.tabs.read from fresh worker tab inventory
        if action == "browser.tabs.read":
            _, tabs_data = self.get_tabs()
            if tabs_data.get("fresh"):
                evidence = {
                    "ok": True,
                    "session_id": tabs_data.get("session_id"),
                    "tab_count": len(tabs_data.get("tabs") or []),
                    "age_seconds": tabs_data.get("age_seconds"),
                    "updated_at": tabs_data.get("updated_at"),
                    "tabs": tabs_data.get("tabs") or [],
                }
                receipt = self._build_receipt(
                    op, fp, "SUCCEEDED", "browser.tabs.read", "ALLOW", evidence, current,
                    extra={"tabs": evidence["tabs"], "session_id": evidence["session_id"], "fencing_token": fence},
                )
                self._store_terminal_receipt(op, fp, fence, action, msg, receipt)
                return 200, receipt

        payload = msg.get("payload") or {}
        if action == "browser.tabs.open":
            url = str(payload.get("url") or msg.get("url") or "")
            parsed = urlparse(url)
            if parsed.scheme.lower() not in ALLOWED_OPEN_SCHEMES or not parsed.netloc:
                receipt = self._build_receipt(op, fp, "DENIED", action, "DENY", {"error": "INVALID_OR_FORBIDDEN_URL", "url": url}, current)
                self._store_terminal_receipt(op, fp, fence, action, msg, receipt)
                return 403, receipt

        # Precondition identity check against fresh tab inventory before enqueueing mutating/observe DOM actions
        if action in {"browser.dom.observe", "browser.dom.action"}:
            pre = msg.get("precondition") or payload.get("precondition") or {}
            tab_id = payload.get("tab_id") or msg.get("tab_id")
            if pre and tab_id is not None:
                _, tabs_data = self.get_tabs(max_age_seconds=30.0)
                if tabs_data.get("ok"):
                    target_tab = next((t for t in (tabs_data.get("tabs") or []) if str(t.get("id")) == str(tab_id)), None)
                    err = _precondition_error(pre, target_tab)
                    if err:
                        receipt = self._build_receipt(
                            op, fp, "DENIED", action, "DENY",
                            {"ok": False, "error": "PRECONDITION_FAILED", "detail": err, "tab_id": tab_id}, current,
                        )
                        self._store_terminal_receipt(op, fp, fence, action, msg, receipt)
                        return 409, receipt

        # Enqueue canonical task for Chrome extension via worker
        task_msg = dict(msg)
        task_msg["action"] = action
        c = self.con()
        try:
            r = c.execute("select * from browser_operation where operation_id=?", (op,)).fetchone()
            if r:
                if r["fingerprint"] != fp:
                    return 409, {"error": "OPERATION_ID_FINGERPRINT_CONFLICT"}
                if r["receipt_json"]:
                    return 200, json.loads(r["receipt_json"])
            else:
                c.execute(
                    "insert into browser_operation(operation_id,fingerprint,state,fence,action,request_json,claimed_at) "
                    "values(?,?,?,?,?,?,?)",
                    (op, fp, "PENDING", fence, action, canon(task_msg), iso()),
                )
                c.commit()
        finally:
            c.close()

        timeout_s = float(payload.get("timeout_seconds") or 12.0)
        timeout_s = min(max(timeout_s, 1.0), 60.0)
        start = time.time()
        while time.time() - start < timeout_s:
            c = self.con()
            try:
                r = c.execute("select receipt_json, state from browser_operation where operation_id=?", (op,)).fetchone()
                if r and r["receipt_json"]:
                    return 200, json.loads(r["receipt_json"])
            finally:
                c.close()
            time.sleep(0.1)

        return 504, {"error": "TIMEOUT", "state": "EFFECT_UNKNOWN" if action == "browser.dom.action" else "PENDING", "operation_id": op}

    def pending(self):
        c = self.con()
        try:
            rows = c.execute("select request_json from browser_operation where state='PENDING' order by claimed_at asc").fetchall()
            return 200, {"tasks": [json.loads(r["request_json"]) for r in rows]}
        finally:
            c.close()

    def claim(self, msg):
        op = msg["operation_id"]
        fp = msg["fingerprint"]
        wid = msg["worker_id"]
        fence = int(msg["fencing_token"])
        current = self.current_worker()
        if not current or current["worker_id"] != wid or int(current["fence"]) != fence:
            return 409, {"error": "STALE_WORKER", "execute": False}
        c = self.con()
        try:
            r = c.execute("select * from browser_operation where operation_id=?", (op,)).fetchone()
            if r:
                if r["fingerprint"] != fp:
                    return 409, {"error": "OPERATION_ID_FINGERPRINT_CONFLICT", "execute": False}
                if r["receipt_json"]:
                    return 200, {"execute": False, "replayed": True, "receipt": json.loads(r["receipt_json"])}
                if r["state"] == "PENDING":
                    c.execute("update browser_operation set state='RUNNING', claimed_at=? where operation_id=?", (iso(), op))
                    c.commit()
                    return 200, {"execute": True, "replayed": False, "state": "RUNNING", "fencing_token": fence}
                return 200, {"execute": False, "replayed": True, "state": r["state"], "fencing_token": int(r["fence"])}
            c.execute(
                "insert into browser_operation(operation_id,fingerprint,state,fence,action,request_json,claimed_at) "
                "values(?,?,?,?,?,?,?)",
                (op, fp, "RUNNING", fence, msg.get("action", "browser.dom.action"), canon(msg), iso()),
            )
            c.commit()
            return 200, {"execute": True, "replayed": False, "state": "RUNNING", "fencing_token": fence}
        finally:
            c.close()

    def complete(self, msg):
        op = msg["operation_id"]
        fence = int(msg["fencing_token"])
        current = self.current_worker()
        if not current or int(current["fence"]) != fence:
            return 409, {"error": "STALE_WORKER"}
        c = self.con()
        try:
            r = c.execute("select * from browser_operation where operation_id=?", (op,)).fetchone()
            if not r:
                return 404, {"error": "UNKNOWN_OPERATION"}
            if int(r["fence"]) != fence:
                return 409, {"error": "FENCE_MISMATCH"}
            if r["receipt_json"]:
                return 200, json.loads(r["receipt_json"])
            evidence = msg.get("evidence") or {}
            ok = evidence.get("ok", True) is not False
            state = "SUCCEEDED" if ok else "FAILED"
            receipt = self._build_receipt(
                op, r["fingerprint"], state, r["action"] or "browser.dom.action", "ALLOW",
                evidence, current, extra={"result": evidence, "fencing_token": fence},
            )
            c.execute(
                "update browser_operation set state=?,receipt_json=?,finished_at=? where operation_id=?",
                (state, canon(receipt), receipt["finished_at"], op),
            )
            c.commit()
            return 200, receipt
        finally:
            c.close()

class App(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, addr, store):
        if addr[0] != "127.0.0.1":
            raise ValueError("loopback only")
        super().__init__(addr, Handler)
        self.store = store

class Handler(BaseHTTPRequestHandler):
    server: App
    def log_message(self, *a): pass
    def sendj(self, status, p):
        try:
            b = canon(p).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b)
            self.wfile.flush()
            self.close_connection = True
        except Exception as e:
            import sys
            print("SENDJ EXCEPTION:", e, file=sys.stderr)

    def body(self):
        n = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(n).decode()) if n else {}

    def do_GET(self):
        try:
            p = urlparse(self.path).path
            if p == "/browser/pending":
                s, o = self.server.store.pending()
                self.sendj(s, o)
                return
            if p == "/browser/tabs":
                s, o = self.server.store.get_tabs()
                self.sendj(s, o)
                return
            if p.startswith("/receipts/"):
                op_id = p.split("/receipts/", 1)[1]
                s, o = self.server.store.get_receipt(op_id)
                self.sendj(s, o)
                return
            if p == "/health":
                w = self.server.store.current_worker()
                latest = self.server.store.latest_worker()
                _, tabs_info = self.server.store.get_tabs()
                presence = {
                    "active": bool(w),
                    "ttl_expired": bool(latest and not w),
                    "last_seen": latest["heartbeat_at"] if latest else None,
                    "session_id": latest["session_id"] if latest else None,
                    "fencing_token": int(latest["fence"]) if latest else None,
                    "worker_id": latest["worker_id"] if latest else None,
                    "tabs_fresh": bool(tabs_info.get("fresh")),
                    "tab_count": len(tabs_info.get("tabs") or []),
                }
                degraded_reason = None
                if presence["ttl_expired"]:
                    degraded_reason = "WORKER_TTL_EXPIRED_STALE"
                elif not latest:
                    degraded_reason = "NO_WORKER_EVER_REGISTERED"

                avail = "AVAILABLE" if w else "UNAVAILABLE"
                resp = {
                    "schema": SCHEMA_HEALTH,
                    "daemon": "UP",
                    "worker": "UP" if w else "DOWN",
                    "transport": "LOCAL",
                    "capabilities": {
                        "browser.tabs.read": avail,
                        "browser.tabs.open": avail,
                        "browser.dom.observe": avail,
                        "browser.dom.action": avail,
                        "browser.debugger.attach": "UNAVAILABLE",
                    },
                    "aggregate": "ONLINE" if w else "DEGRADED",
                    "worker_ref": w["worker_id"] if w else None,
                    "fencing_token": int(w["fence"]) if w else None,
                    "presence": presence,
                    "degraded_reason": degraded_reason,
                }
                self.sendj(200, resp)
                return
            self.sendj(404, {"error": "NOT_FOUND"})
        except Exception as e:
            import sys, traceback
            traceback.print_exc(file=sys.stderr)
            self.sendj(500, {"error": "INTERNAL_ERROR", "detail": str(e)})

    def do_POST(self):
        try:
            p = urlparse(self.path).path
            b = self.body()
            if p == "/execute":
                s, o = self.server.store.execute_op(b)
                self.sendj(s, o)
                return
            if p == "/worker/register":
                self.sendj(200, self.server.store.register(b["worker_id"], b["session_id"], b.get("capabilities") or []))
                return
            if p == "/worker/heartbeat":
                self.sendj(200, {"ok": self.server.store.heartbeat(b["worker_id"], b["fencing_token"])})
                return
            if p == "/worker/tabs":
                s, o = self.server.store.update_tabs(b["worker_id"], b["fencing_token"], b.get("tabs") or [])
                self.sendj(s, o)
                return
            if p == "/browser/claim":
                s, o = self.server.store.claim(b)
                self.sendj(s, o)
                return
            if p == "/browser/complete":
                s, o = self.server.store.complete(b)
                self.sendj(s, o)
                return
            self.sendj(404, {"error": "NOT_FOUND"})
        except (ValueError, KeyError, TypeError) as e:
            self.sendj(400, {"error": "BAD_REQUEST", "detail": str(e)})
        except Exception as e:
            import sys, traceback
            traceback.print_exc(file=sys.stderr)
            self.sendj(500, {"error": "INTERNAL_ERROR", "detail": str(e)})

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db", required=True)
    p.add_argument("--port", type=int, required=True)
    a = p.parse_args()
    app = App(("127.0.0.1", a.port), Store(a.db))
    port = app.server_address[1]
    print(canon({"state": "UP", "port": port, "db": str(Path(a.db).resolve())}), flush=True)
    app.serve_forever()

if __name__ == "__main__":
    main()
