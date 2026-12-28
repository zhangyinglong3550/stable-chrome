#!/usr/bin/env python3
"""stable-chrome local bridge server (stdlib only).

CLI/Agent posts commands to HTTP API; Chrome extension long-polls and returns results.
This inverts native-messaging direction so agents can initiate control without CDP 9222.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import threading
import time
import traceback
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

HOST = os.getenv("STABLE_CHROME_HOST", "127.0.0.1")
PORT = int(os.getenv("STABLE_CHROME_PORT", "19527"))
EXT_ONLINE_TTL_MS = int(os.getenv("STABLE_CHROME_EXT_TTL_MS", "32000"))
DEFAULT_TIMEOUT_MS = int(os.getenv("STABLE_CHROME_CMD_TIMEOUT_MS", "20000"))
LOG_DIR = Path(os.getenv("STABLE_CHROME_LOG_DIR", str(Path(__file__).resolve().parent.parent / "logs")))
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "bridge.log"

_lock = threading.RLock()
# Python 字典保持插入顺序。等待、出队、超时删除和会话交接共用一把锁。
_changed = threading.Condition(_lock)
_pending: Dict[str, dict] = {}
_poll_serial = 0
_events = deque(maxlen=24)
_retired = deque(maxlen=64)
_reconnect = False
MAX_BODY = 32 * 1024 * 1024
_extension = {
    "lastSeenMs": 0,
    "extensionId": None,
    "version": None,
    "helloCount": 0,
    "instanceId": None,
    "generation": 0,
    "startedAtMs": 0,
    "connectedAtMs": 0,
    "lastHelloMs": 0,
    "lastPollMs": 0,
    "lastExecutingMs": 0,
    "lastResultMs": 0,
    "executing": None,
}
_stats = {
    "cmds": 0,
    "ok": 0,
    "err": 0,
    "startedAt": time.time(),
}


_logger = logging.Logger("stable-chrome.bridge")
_logger.setLevel(logging.INFO)
_file = RotatingFileHandler(LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=5,
                            encoding="utf-8", delay=True)
_file.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
_logger.addHandler(_file)


def log(msg: str) -> None:
    _logger.info(msg)


def now_ms() -> int:
    return int(time.time() * 1000)


def extension_online() -> bool:
    with _lock:
        last = int(_extension.get("lastSeenMs") or 0)
    return last > 0 and (now_ms() - last) <= EXT_ONLINE_TTL_MS


class StaleSession(Exception):
    pass


def session(meta: dict) -> tuple:
    instance = meta.get("instanceId") or None
    generation = int(meta.get("generation") or 0)
    if instance is not None and (not isinstance(instance, str) or len(instance) > 128 or generation < 1):
        raise ValueError("invalid worker session")
    if not instance and generation:
        raise ValueError("missing instanceId")
    return instance, generation


def touch(field: str) -> None:
    _extension[field] = _extension["lastSeenMs"] = now_ms()


def expired(item: dict) -> bool:
    return now_ms() >= item["expiresAt"] or time.monotonic() >= item["deadline"]


def finish(item: dict, error=None, result=None) -> None:
    item.update(done=True, error=error, result=result)
    item["event"].set()


def register(meta: dict) -> bool:
    """Only hello can change the active worker. Old extensions use (None, 0)."""
    global _reconnect
    incoming = session(meta)
    instance, generation = incoming
    started = int(meta.get("startedAtMs") or 0)
    executing_id = meta.get("executingId")
    with _changed:
        current = session(_extension)
        if incoming != current:
            if executing_id or (current[0] and (
                not instance or instance in _retired or
                (instance == current[0] and generation < current[1]) or
                (instance != current[0] and started < _extension["startedAtMs"])
            )):
                raise StaleSession("obsolete worker")
            if current[0] and current[0] != instance:
                _retired.append(current[0])
            for item in _pending.values():
                if not item["done"]:
                    finish(item, "worker replaced, command not replayed")
            _extension.update(instanceId=instance, generation=generation, startedAtMs=started, connectedAtMs=now_ms(),
                              lastPollMs=0, lastExecutingMs=0, lastResultMs=0, executing=None)
            _reconnect = False
            _changed.notify_all()
        if executing_id:
            item = _pending.get(executing_id)
            if not item or not item["delivered"] or item["done"] or expired(item):
                raise StaleSession("command expired or unknown")
            _extension["lastExecutingMs"] = now_ms()
        for key in ("extensionId", "version"):
            if meta.get(key):
                _extension[key] = meta[key]
        if not _extension["helloCount"]:
            _extension["connectedAtMs"] = now_ms()
            log(f"first hello version={_extension['version']} instance={instance}")
        _extension["helloCount"] += 1
        touch("lastHelloMs")
        event = meta.get("event")
        if event in ("boot", "installed", "startup", "alarm", "popup", "watchdog",
                     "reconnected", "recover", "command-timeout", "reload", "tab", "window"):
            record = dict(atMs=now_ms(), event=event, instanceId=instance, generation=generation)
            _events.append(record)
            log(f"worker event={event} instance={instance} generation={generation} version={_extension['version']}")
        return _reconnect and not executing_id


def make_cmd(cmd_type: str, params: Optional[dict], timeout_ms: int) -> dict:
    item = {
        "id": f"cmd_{uuid.uuid4().hex[:12]}", "type": cmd_type,
        "params": params or {}, "timeoutMs": timeout_ms,
        "expiresAt": now_ms() + timeout_ms,
        "deadline": time.monotonic() + timeout_ms / 1000,
        "event": threading.Event(), "delivered": False, "done": False,
    }
    with _changed:
        _pending[item["id"]] = item
        _stats["cmds"] += 1
        _changed.notify_all()
    return item


def poll(meta: dict, wait_ms: int) -> Optional[dict]:
    global _poll_serial
    until = time.monotonic() + wait_ms / 1000
    with _changed:
        if session(meta) != session(_extension):
            raise StaleSession("hello required")
        active = _extension["executing"]
        if active and now_ms() < active["expiresAt"] and active["id"] in _pending:
            raise StaleSession("previous command still in flight")
        _poll_serial += 1
        serial = _poll_serial
        _changed.notify_all()
        touch("lastPollMs")  # 只有真实入站请求能刷新在线时间
        _extension["executing"] = None
        while serial == _poll_serial and session(meta) == session(_extension):
            for item in _pending.values():
                if item["done"] or item["delivered"] or expired(item):
                    continue
                item["delivered"] = True
                _extension["executing"] = {k: item[k] for k in ("id", "type", "expiresAt")}
                _extension["executing"]["dispatchedAtMs"] = now_ms()
                return {k: item[k] for k in ("id", "type", "params", "timeoutMs", "expiresAt")}
            remaining = until - time.monotonic()
            if remaining <= 0:
                return None
            _changed.wait(remaining)
        raise StaleSession("poll superseded")


def wait_cmd(item: dict, timeout_ms: int) -> dict:
    item["event"].wait(max(0, item["deadline"] - time.monotonic()))
    with _lock:
        _pending.pop(item["id"])
        if not item["done"]:
            finish(item, f"timeout after {timeout_ms}ms waiting for extension")
        ok = item["error"] is None
        _stats["ok" if ok else "err"] += 1
        return {"ok": ok, "id": item["id"], "type": item["type"],
                **({"result": item["result"]} if ok else {"error": item["error"]})}


def complete_cmd(body: dict) -> bool:
    with _lock:
        if session(body) != session(_extension):
            raise StaleSession("obsolete result")
        cmd_id = body["id"]
        item = _pending.get(cmd_id)
        if not item or not item["delivered"] or item["done"] or expired(item):
            return False
        touch("lastResultMs")
        if (_extension["executing"] or {}).get("id") == cmd_id:
            _extension["executing"] = None
        error = None if body.get("ok") else body.get("error") or "unknown error"
        finish(item, error, body.get("result"))
        return True


def doctor_payload() -> dict:
    with _lock:
        ext = dict(_extension)
        stats = dict(_stats)
        pending = len(_pending)
        qsize = sum(not i["delivered"] and not i["done"] and not expired(i) for i in _pending.values())
        ext["recentEvents"] = list(_events)
        ext["online"] = extension_online()
        ext["ageMs"] = now_ms() - ext["lastSeenMs"] if ext["lastSeenMs"] else None
    if not ext["online"]:
        status = "sw_silent"
    elif ext["executing"]:
        status = "command_stuck" if now_ms() >= ext["executing"]["expiresAt"] else "executing"
    elif now_ms() - (ext["lastPollMs"] or ext["connectedAtMs"]) > 30000:
        status = "poll_stalled"
    elif not ext["lastPollMs"]:
        status = "connecting"
    else:
        status = "ready"
    ext["status"] = status
    return {
        "ok": True,
        "bridge": {
            "host": HOST, "port": PORT, "pid": os.getpid(),
            "uptimeSec": int(time.time() - stats["startedAt"]),
            "pendingCmds": pending, "queueSize": qsize, "stats": stats,
        },
        "extension": ext,
        "hints": _doctor_hints(ext["online"], ext),
    }


def _doctor_hints(online: bool, ext: dict) -> list:
    hints = []
    if not online:
        hints.append("未收到近期扩展请求，运行 sbc recover 或在扩展弹窗点唤醒。")
    elif ext["status"] in ("command_stuck", "poll_stalled"):
        hints.append("扩展有心跳但命令通道停滞，运行 sbc recover。")
    elif ext["status"] == "connecting":
        hints.append("已收到扩展首报，等待首次轮询。")
    elif ext["status"] == "executing":
        hints.append("已有命令执行中，请等待结果。")
    else:
        hints.append("扩展在线，可执行 sbc open-tabs / sbc start-task。")
    if not ext.get("extensionId"):
        hints.append("尚未收到 extensionId；扩展 hello 后会自动上报。")
    return hints


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, fmt: str, *args) -> None:
        # 不记录请求参数或命令内容。
        path = getattr(self, "path", "").split("?")[0]
        log(f"HTTP {self.command} {path} {args[1] if len(args) > 1 else fmt}")

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise OverflowError("request body too large")
        if length < 0 or self.headers.get("Transfer-Encoding"):
            raise ValueError("invalid request length")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("incomplete request")
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("expected JSON object")
        return payload

    def _send(self, code: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send(200, {"ok": True})

    def do_GET(self) -> None:  # noqa: N802
        self._handle(self._get)

    def do_POST(self) -> None:  # noqa: N802
        self._handle(self._post)

    def _handle(self, dispatch) -> None:
        try:
            code, payload = dispatch()
        except StaleSession as e:
            code, payload = 409, {"ok": False, "error": str(e)}
        except (ValueError, TypeError, OverflowError) as e:
            self.close_connection = True
            code = 413 if isinstance(e, OverflowError) else 400
            payload = {"ok": False, "error": str(e)}
        except (ConnectionError, TimeoutError) as e:
            self.close_connection = True
            log(f"client disconnected: {e}")
            return
        except Exception as e:
            log(f"handler error: {e}\n{traceback.format_exc()}")
            code, payload = 500, {"ok": False, "error": str(e)}
        try:
            self._send(code, payload)
        except (ConnectionError, TimeoutError) as e:
            self.close_connection = True
            log(f"response interrupted: {e}")

    def _get(self) -> tuple:
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            ext = doctor_payload()["extension"]
            return 200, {"ok": True, "bridge": True, "extensionOnline": ext["online"],
                         "lastSeenMs": ext["lastSeenMs"], "extension": ext}
        if parsed.path == "/doctor":
            return 200, doctor_payload()
        if parsed.path == "/ext/poll":
            meta = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            wait_ms = max(0, min(int(meta.get("waitMs", 25000)), 30000))
            return 200, {"ok": True, "cmd": poll(meta, wait_ms)}
        return 404, {"ok": False, "error": "unknown path"}

    def _post(self) -> tuple:
        global _reconnect
        path = urlparse(self.path).path
        body = self._read_json()
        if path == "/ext/hello":
            reconnect = register(body)
            return 200, {
                "ok": True, "reconnect": reconnect,
                "pollUrl": f"http://{HOST}:{PORT}/ext/poll",
                "resultUrl": f"http://{HOST}:{PORT}/ext/result",
            }
        if path == "/ext/result":
            if not body.get("id"):
                raise ValueError("missing id")
            return 200, {"ok": True, "accepted": complete_cmd(body)}
        if path == "/recover":
            # 由独立心跳带回换代信号，避免把修复命令排在堵塞的队列里。
            with _lock:
                ext = doctor_payload()["extension"]
                if session(body) != session(ext) or ext["status"] not in ("poll_stalled", "command_stuck"):
                    raise StaleSession("worker state changed")
                _reconnect = True
            return 200, {"ok": True}
        if path == "/cmd":
            cmd_type = body.get("type")
            if not isinstance(cmd_type, str) or not cmd_type:
                raise ValueError("missing type")
            timeout_ms = max(1000, min(int(body.get("timeoutMs") or DEFAULT_TIMEOUT_MS), 120000))
            params = body.get("params") if isinstance(body.get("params"), dict) else {}
            for k, v in body.items():
                if k not in ("type", "timeoutMs", "params") and k not in params:
                    params[k] = v
            with _lock:
                if not extension_online():
                    return 503, {"ok": False, "error": "extension offline: run sbc recover",
                                 "doctor": doctor_payload()}
                item = make_cmd(cmd_type, params, timeout_ms)
            log(f"cmd queued {item['id']} type={cmd_type}")
            result = wait_cmd(item, timeout_ms)
            if not result["ok"]:
                log(f"cmd failed {item['id']} delivered={item['delivered']} expired={expired(item)}")
            code = 200 if result["ok"] else 504 if "timeout" in str(result.get("error")) else 400
            return code, result
        return 404, {"ok": False, "error": "unknown path"}


def main() -> int:
    global HOST, PORT
    parser = argparse.ArgumentParser(description="stable-chrome bridge server")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    HOST, PORT = server.server_address[:2]
    if os.getenv("STABLE_CHROME_MANAGED") == "1":
        (LOG_DIR / "bridge.pid").write_text(str(os.getpid()), encoding="utf-8")
    log(f"stable-chrome bridge listening on http://{HOST}:{PORT} pid={os.getpid()}")
    log("waiting for Chrome extension to poll /ext/poll ...")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("shutting down")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
