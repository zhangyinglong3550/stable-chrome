"""Exercise the real threaded HTTP handlers on an ephemeral loopback port."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import importlib.util
import json
from pathlib import Path
import threading
import time

import pytest

ROOT = Path(__file__).parents[1]
WORKER = dict(instanceId="worker-1", startedAtMs=100, generation=1, version="0.2.4")
POLL = "/ext/poll?instanceId=worker-1&generation=1"


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("STABLE_CHROME_LOG_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("test_bridge", ROOT / "bridge/server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    server = mod.ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,))
    thread.start()

    def send(path, body=None):
        conn = http.client.HTTPConnection(*server.server_address, timeout=4)
        try:
            conn.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body))
            res = conn.getresponse()
            return res.status, json.loads(res.read())
        finally:
            conn.close()

    mod.send = send
    try:
        yield mod
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        mod._file.close()


def until(test):
    limit = time.monotonic() + 2
    while not test():
        assert time.monotonic() < limit, "timed out waiting for server state"
        time.sleep(0.005)


def test_timeout_and_late_reconnect_never_replay(bridge):
    send = bridge.send
    assert send("/cmd", {"type": "click"})[0] == 503
    assert send("/ext/hello", WORKER)[0] == 200
    status, result = send("/cmd", {"type": "click", "timeoutMs": 1000})
    assert status == 504 and "timeout" in result["error"]
    assert send("/doctor")[1]["bridge"]["queueSize"] == 0
    assert send(POLL + "&waitMs=0")[1]["cmd"] is None
    assert not send("/ext/result", dict(WORKER, id=result["id"], ok=True))[1]["accepted"]


def test_deadline_checked_while_waiter_still_present(bridge, monkeypatch):
    bridge.register(WORKER)
    old = bridge.make_cmd("click", {}, 20000)
    old["expiresAt"] = bridge.now_ms() - 1
    fresh = bridge.make_cmd("ping", {}, 20000)
    assert bridge.poll(WORKER, 0)["id"] == fresh["id"]
    assert not old["delivered"]
    monkeypatch.setattr(bridge, "now_ms", lambda: fresh["expiresAt"])
    assert bridge.send("/ext/hello", dict(WORKER, executingId=fresh["id"]))[0] == 409
    assert bridge.doctor_payload()["extension"]["status"] == "command_stuck"


def test_killed_worker_and_overlapping_poll_cannot_steal_command(bridge):
    send = bridge.send
    send("/ext/hello", dict(WORKER, event="boot"))
    with ThreadPoolExecutor() as pool:
        first = pool.submit(send, POLL + "&waitMs=3000")
        until(lambda: bridge._poll_serial == 1)
        second = pool.submit(send, POLL + "&waitMs=3000")
        assert first.result()[0] == 409
        assert send("/ext/hello", dict(WORKER, generation=2))[0] == 200
        assert second.result()[0] == 409
    assert send("/ext/hello", WORKER)[0] == 409
    assert send(POLL + "&waitMs=0")[0] == 409
    newer = dict(WORKER, instanceId="worker-2", startedAtMs=200)
    assert send("/ext/hello", newer)[0] == 200
    assert send("/ext/hello", dict(WORKER, generation=3))[0] == 409
    assert send("/ext/hello", {"version": "0.2.3"})[0] == 409
    assert send("/ext/result", dict(WORKER, id="old"))[0] == 409
    assert send("/doctor")[1]["extension"]["instanceId"] == "worker-2"


def test_new_session_fails_old_pending_instead_of_replaying(bridge):
    bridge.register(WORKER)
    item = bridge.make_cmd("click", {}, 5000)
    new = dict(WORKER, generation=2)
    bridge.register(new)
    assert bridge.poll(new, 0) is None
    assert "not replayed" in bridge.wait_cmd(item, 5000)["error"]


def test_execution_and_result_are_distinct_from_heartbeat(bridge):
    send = bridge.send
    send("/ext/hello", dict(WORKER, event="boot"))
    with ThreadPoolExecutor() as pool:
        waiting = pool.submit(send, "/cmd", {"type": "eval", "timeoutMs": 3000})
        cmd = send(POLL + "&waitMs=1500")[1]["cmd"]
        assert cmd["expiresAt"] > bridge.now_ms()
        send("/ext/hello", dict(WORKER, executingId=cmd["id"]))
        send("/ext/hello", dict(WORKER, event="alarm"))
        ext = send("/doctor")[1]["extension"]
        assert ext["status"] == "executing" and ext["executing"]["id"] == cmd["id"]
        assert 0 < ext["lastPollMs"] <= ext["lastExecutingMs"] <= ext["lastHelloMs"]
        assert ext["lastResultMs"] == 0 and ext["recentEvents"][-1]["event"] == "alarm"
        assert send("/recover", WORKER)[0] == 409
        assert send("/ext/result", dict(WORKER, id=cmd["id"], ok=True, result=7))[1]["accepted"]
        assert waiting.result()[1]["result"] == 7
    ext = send("/health")[1]["extension"]
    assert ext["lastResultMs"] > 0 and ext["executing"] is None and ext["status"] == "ready"


def test_pre_upgrade_client_can_receive_reload(bridge):
    send = bridge.send
    send("/ext/hello", {"version": "0.2.3"})
    with ThreadPoolExecutor() as pool:
        waiting = pool.submit(send, "/cmd", {"type": "reloadExtension", "timeoutMs": 3000})
        cmd = send("/ext/poll?waitMs=1000")[1]["cmd"]
        assert cmd["type"] == "reloadExtension"
        send("/ext/result", dict(id=cmd["id"], ok=True, result={"reloading": True}))
        assert waiting.result()[1]["result"]["reloading"]
    send("/ext/hello", WORKER)
    assert send("/ext/poll?waitMs=0")[0] == 409


def test_heartbeat_recovery_outside_blocked_poll(bridge):
    bridge.register(WORKER)
    bridge._extension["lastPollMs"] = bridge.now_ms() - 31000
    assert bridge.doctor_payload()["extension"]["status"] == "poll_stalled"
    assert bridge.send("/recover", WORKER)[0] == 200
    assert bridge.send("/ext/hello", WORKER)[1]["reconnect"]
    assert not bridge.send("/ext/hello", dict(WORKER, generation=2))[1]["reconnect"]


def test_log_rotation_and_http_limits(bridge):
    assert bridge.Handler.timeout == 30
    bridge.MAX_BODY = 32
    assert bridge.send("/ext/hello", {"unexpected": "x"*100})[0] == 413
    assert bridge.send("/health")[0] == 200
    bridge._file.maxBytes = 120
    for i in range(20):
        bridge.log(f"{i} " + "a"*60)
    files = list(bridge.LOG_DIR.glob("bridge.log.*"))
    assert len(files) == 5 and "19 " in bridge.LOG_FILE.read_text()


def test_same_generation_cannot_run_two_commands_in_parallel(bridge):
    bridge.register(WORKER)
    first = bridge.make_cmd("click", {}, 20000)
    second = bridge.make_cmd("ping", {}, 20000)
    assert bridge.poll(WORKER, 0)["id"] == first["id"]
    assert bridge.send(POLL + "&waitMs=0")[0] == 409
    assert bridge.doctor_payload()["extension"]["executing"]["id"] == first["id"]
    assert bridge.complete_cmd(dict(WORKER, id=first["id"], ok=True))
    assert bridge.poll(WORKER, 0)["id"] == second["id"]


def test_hello_without_first_poll_becomes_stalled(bridge, monkeypatch):
    bridge.register(WORKER)
    assert bridge.doctor_payload()["extension"]["status"] == "connecting"
    later = bridge.now_ms() + 31000
    monkeypatch.setattr(bridge, "now_ms", lambda: later)
    bridge.register(WORKER)
    ext = bridge.doctor_payload()["extension"]
    assert ext["online"] and ext["status"] == "poll_stalled" and not ext["lastPollMs"]
