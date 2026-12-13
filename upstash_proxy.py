#!/usr/bin/env python3
"""Local caching proxy in front of Upstash Redis REST.

The bot talks to this proxy (localhost) instead of Upstash directly.
Reads are fetched from Upstash once per key per process lifetime and then
served from memory. Writes are kept locally and synced back to Upstash
periodically (only dirty keys), so a chatty bot uses a few hundred
Upstash commands per day instead of hundreds of thousands.

Safety rule: a key is only synced back if it was successfully loaded
from Upstash at least once (including a successful "does not exist"
answer). If Upstash was unreachable / rate-limited at load time, sync
for that key is held and retried, so local data created in ignorance
can never silently overwrite the real data in Upstash.
"""
import json, os, signal, sys, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REAL_URL = os.environ.get("REAL_UPSTASH_REDIS_REST_URL", "").rstrip("/")
REAL_TOKEN = os.environ.get("REAL_UPSTASH_REDIS_REST_TOKEN", "")
PORT = int(os.environ.get("PROXY_PORT", "18081"))
SYNC_INTERVAL = int(os.environ.get("PROXY_SYNC_INTERVAL_SEC", "600"))
SYNC_LOGS = os.environ.get("PROXY_SYNC_LOGS", "0") == "1"
SNAPSHOT = os.environ.get("PROXY_SNAPSHOT_FILE", "/app/data/upstash-proxy-snapshot.json")
LOG_KEY_SUFFIX = ":logs"

lock = threading.RLock()
# key -> {"type": "string"|"list", "value": str|list, "loaded": bool, "dirty": bool, "deleted": bool}
store = {}
stats = {"upstream_commands": 0, "local_commands": 0, "syncs": 0, "sync_errors": 0}

def log(msg):
    print(f"[upstash-proxy] {msg}", flush=True)

def upstream(cmd):
    """Run one command against real Upstash. Returns result or raises."""
    if not REAL_URL:
        raise RuntimeError("REAL_UPSTASH_REDIS_REST_URL not set")
    data = json.dumps(cmd).encode()
    req = urllib.request.Request(REAL_URL + "/", data=data, method="POST",
        headers={"Authorization": f"Bearer {REAL_TOKEN}", "Content-Type": "application/json"})
    with lock:
        stats["upstream_commands"] += 1
    with urllib.request.urlopen(req, timeout=15) as resp:
        out = json.loads(resp.read().decode())
    if isinstance(out, dict) and "error" in out:
        raise RuntimeError(str(out["error"]))
    return out.get("result") if isinstance(out, dict) else out

def save_snapshot():
    try:
        os.makedirs(os.path.dirname(SNAPSHOT) or ".", exist_ok=True)
        tmp = SNAPSHOT + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"store": store, "stats": stats}, f)
        os.replace(tmp, SNAPSHOT)
    except Exception as e:
        log(f"snapshot save failed: {e}")

def load_snapshot():
    try:
        with open(SNAPSHOT) as f:
            data = json.load(f)
        for k, v in data.get("store", {}).items():
            # After a restart, values from the snapshot are a cache, not
            # proof of what Upstash holds: force a reload before sync.
            v["loaded"] = False
            store[k] = v
        log(f"snapshot loaded: {len(store)} keys")
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"snapshot load failed: {e}")

def ensure_loaded(key, want_type):
    """Fetch key from Upstash once. Returns True if we know its real state."""
    entry = store.get(key)
    if entry and entry.get("loaded"):
        return True
    try:
        if want_type == "list":
            result = upstream(["LRANGE", key, 0, -1])
            value = result if isinstance(result, list) else []
            # Keep any local appends made before a successful load.
            if entry and entry.get("dirty") and entry.get("type") == "list":
                value = value + [x for x in entry["value"] if x not in value]
            store[key] = {"type": "list", "value": value, "loaded": True,
                          "dirty": bool(entry and entry.get("dirty")), "deleted": False}
        else:
            result = upstream(["GET", key])
            if entry and entry.get("dirty") and result is not None and entry.get("value") != result:
                # Local data was created while Upstash was unreachable and
                # real data exists: never overwrite it silently.
                log(f"CONFLICT on {key}: real Upstash value exists and differs from local; holding sync for this key")
                entry["loaded"] = False
                entry["conflict"] = True
                return False
            if entry and entry.get("dirty"):
                entry["loaded"] = True
                entry.pop("conflict", None)
            else:
                store[key] = {"type": "string", "value": result, "loaded": True,
                              "dirty": False, "deleted": result is None}
        return True
    except Exception as e:
        log(f"load {key} from Upstash failed (will retry): {e}")
        if key not in store:
            store[key] = {"type": want_type, "value": [] if want_type == "list" else None,
                          "loaded": False, "dirty": False, "deleted": False}
        return False

def execute(cmd):
    if not isinstance(cmd, list) or not cmd:
        return None
    name = str(cmd[0]).upper()
    args = cmd[1:]
    with lock:
        stats["local_commands"] += 1
        if name == "PING":
            return "PONG"
        if name == "GET" and args:
            key = str(args[0]); ensure_loaded(key, "string")
            e = store.get(key, {})
            return None if e.get("deleted") else e.get("value")
        if name == "SET" and len(args) >= 2:
            key = str(args[0])
            loaded_before = store.get(key, {}).get("loaded", False)
            if not loaded_before:
                ensure_loaded(key, "string")
            e = store.setdefault(key, {"type": "string", "value": None, "loaded": False, "dirty": False, "deleted": False})
            if e.get("conflict"):
                e["value"] = args[1]; e["deleted"] = False; e["dirty"] = True
                return "OK"
            e.update({"type": "string", "value": args[1], "deleted": False, "dirty": True})
            return "OK"
        if name == "DEL" and args:
            n = 0
            for a in args:
                key = str(a)
                if not store.get(key, {}).get("loaded", False):
                    ensure_loaded(key, "string")
                e = store.setdefault(key, {"type": "string", "value": None, "loaded": False, "dirty": False, "deleted": False})
                if not e.get("deleted"):
                    n += 1
                e.update({"value": None, "deleted": True, "dirty": True})
            return n
        if name in ("RPUSH", "LPUSH") and len(args) >= 2:
            key = str(args[0])
            if key not in store:
                ensure_loaded(key, "list")
            e = store.setdefault(key, {"type": "list", "value": [], "loaded": False, "dirty": False, "deleted": False})
            if e.get("type") != "list":
                e.update({"type": "list", "value": []})
            vals = [str(x) for x in args[1:]]
            if name == "RPUSH":
                e["value"].extend(vals)
            else:
                for v in vals:
                    e["value"].insert(0, v)
            e["deleted"] = False; e["dirty"] = True
            return len(e["value"])
        if name == "LRANGE" and len(args) >= 3:
            key = str(args[0])
            if key not in store:
                ensure_loaded(key, "list")
            e = store.get(key, {})
            lst = e.get("value") if e.get("type") == "list" and not e.get("deleted") else []
            start, stop = int(args[1]), int(args[2])
            n = len(lst)
            if start < 0: start = max(0, n + start)
            if stop < 0: stop = n + stop
            return lst[start:stop + 1]
        if name == "LTRIM" and len(args) >= 3:
            key = str(args[0])
            e = store.get(key)
            if e and e.get("type") == "list":
                start, stop = int(args[1]), int(args[2]); lst = e["value"]; n = len(lst)
                if start < 0: start = max(0, n + start)
                if stop < 0: stop = n + stop
                e["value"] = lst[start:stop + 1]; e["dirty"] = True
            return "OK"
        if name == "LLEN" and args:
            key = str(args[0])
            if key not in store:
                ensure_loaded(key, "list")
            e = store.get(key, {})
            return len(e["value"]) if e.get("type") == "list" and not e.get("deleted") else 0
        log(f"unsupported command passed through to Upstash: {name}")
    return upstream(cmd)

def sync_once(reason="interval"):
    with lock:
        items = [(k, dict(v)) for k, v in store.items() if v.get("dirty")]
    synced = 0
    for key, e in items:
        if key.endswith(LOG_KEY_SUFFIX) and not SYNC_LOGS:
            with lock:
                if key in store: store[key]["dirty"] = False
            continue
        if e.get("conflict"):
            continue
        if not e.get("loaded"):
            if not ensure_loaded(key, e.get("type", "string")):
                continue
            with lock:
                e = dict(store.get(key, e))
            if e.get("conflict") or not e.get("dirty"):
                continue
        try:
            if e.get("deleted"):
                upstream(["DEL", key])
            elif e.get("type") == "list":
                upstream(["DEL", key])
                vals = e.get("value") or []
                for i in range(0, len(vals), 100):
                    upstream(["RPUSH", key] + vals[i:i + 100])
            else:
                upstream(["SET", key, e.get("value")])
            with lock:
                if key in store and store[key].get("value") == e.get("value"):
                    store[key]["dirty"] = False
            synced += 1
        except Exception as ex:
            with lock:
                stats["sync_errors"] += 1
            log(f"sync {key} failed (kept dirty, will retry): {ex}")
    with lock:
        stats["syncs"] += 1
        save_snapshot()
    log(f"sync ({reason}): {synced} keys, upstream commands so far={stats['upstream_commands']}, local commands={stats['local_commands']}")

def sync_loop():
    while True:
        time.sleep(SYNC_INTERVAL)
        try:
            sync_once()
        except Exception as e:
            log(f"sync loop error: {e}")

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def _send(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.path in ("/healthz", "/proxy-healthz"):
            with lock:
                self._send({"ok": True, "stats": stats, "keys": len(store),
                            "dirty": sum(1 for v in store.values() if v.get("dirty")),
                            "conflicts": [k for k, v in store.items() if v.get("conflict")]})
            return
        # Upstash REST path style: /get/<key>
        parts = [p for p in self.path.split("/") if p]
        if parts:
            from urllib.parse import unquote
            cmd = [parts[0].upper()] + [unquote(p) for p in parts[1:]]
            try:
                self._send({"result": execute(cmd)})
            except Exception as e:
                self._send({"error": str(e)}, 500)
            return
        self._send({"result": None})
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            parsed = json.loads(body) if body else []
        except Exception:
            self._send({"error": "bad json"}, 400); return
        try:
            if self.path.startswith("/pipeline") or self.path.startswith("/multi-exec"):
                self._send([{"result": execute(c)} for c in parsed])
            elif isinstance(parsed, list) and parsed and isinstance(parsed[0], list):
                self._send([{"result": execute(c)} for c in parsed])
            else:
                self._send({"result": execute(parsed)})
        except Exception as e:
            self._send({"error": str(e)}, 500)

def main():
    load_snapshot()
    threading.Thread(target=sync_loop, daemon=True).start()
    def handle_signal(signum, frame):
        log(f"signal {signum}: final sync")
        try:
            sync_once("shutdown")
        finally:
            os._exit(0)
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    log(f"listening on 127.0.0.1:{PORT}, sync every {SYNC_INTERVAL}s, sync_logs={SYNC_LOGS}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()

if __name__ == "__main__":
    main()
