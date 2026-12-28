"""sbc setup：图标生成、skill 拷贝、Agent 入口文案。"""

import importlib.machinery
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_sbc():
    path = ROOT / "cli" / "sbc"
    loader = importlib.machinery.SourceFileLoader("sbc", str(path))
    spec = importlib.util.spec_from_loader("sbc", loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ensure_icons_writes_pngs(tmp_path: Path):
    sbc = load_sbc()
    out = sbc.ensure_icons(tmp_path / "icons")
    for size in (16, 48, 128):
        p = out / f"icon{size}.png"
        assert p.is_file() and p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_install_skills_copies_skill_and_config(tmp_path: Path):
    sbc = load_sbc()
    dests = sbc.default_skill_dirs(tmp_path)
    written = sbc.install_skills(
        ROOT / "skill" / "SKILL.md",
        dests,
        {"root": str(ROOT), "bridge": "http://127.0.0.1:19527"},
    )
    assert len(written) == 4
    for dest in dests:
        text = (dest / "SKILL.md").read_text(encoding="utf-8")
        assert text.startswith("---")
        assert "sbc setup" in text
        cfg = json.loads((dest / "config.json").read_text(encoding="utf-8"))
        assert cfg["root"] == str(ROOT)


def test_agents_md_tells_any_agent_to_run_setup():
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "python3 cli/sbc setup" in text
    assert r"python cli\sbc setup" in text
    assert "extensionDir" in text


def test_cold_start_waits_for_first_hello_and_poll(monkeypatch):
    sbc = load_sbc()
    replies = iter([
        {"ok": True, "extension": {"online": False}},
        {"ok": True, "extension": {"online": True, "status": "connecting"}},
        {"ok": True, "extension": {"online": True, "status": "ready"}},
    ])
    sleeps = []
    monkeypatch.setattr(sbc, "http_json", lambda *a, **kw: next(replies))
    monkeypatch.setattr(sbc.time, "sleep", sleeps.append)
    assert sbc.wait_doctor(2.5)["diagnosis"] == "ready"
    assert sleeps == [0.2, 0.2]


def test_managed_service_install_start_stop_uninstall(monkeypatch, tmp_path):
    sbc = load_sbc()
    calls = []
    active = False

    def launch(*args):
        nonlocal active
        calls.append(args[0])
        if args[0] == "list":
            return sbc.subprocess.CompletedProcess(args, 0 if active else 113, '"PID" = 123;', "")
        active = args[0] == "bootstrap"
        return sbc.subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(sbc, "PLIST", tmp_path / "agent.plist")
    monkeypatch.setattr(sbc, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sbc, "DEFAULT_BRIDGE", sbc.LOCAL_BRIDGE)
    monkeypatch.setattr(sbc.sys, "platform", "darwin")
    monkeypatch.setattr(sbc.os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(sbc, "launchctl", launch)
    monkeypatch.setattr(sbc.socket.socket, "connect_ex", lambda *a: 61)
    monkeypatch.setattr(sbc, "http_json", lambda *a, **kw: {"ok": True, "bridge": {"pid": 123}})
    assert sbc.manage_service("install")["pid"] == 123
    plist = sbc.plistlib.loads(sbc.PLIST.read_bytes())
    assert plist["KeepAlive"] and plist["RunAtLoad"] and plist["ThrottleInterval"] > 0
    assert plist["ProgramArguments"][:2] == ["/usr/bin/env", "-i"]
    assert sbc.manage_service("start")["pid"] == 123 and calls.count("bootstrap") == 1
    assert not sbc.manage_service("stop")["loaded"]
    assert sbc.manage_service("start")["pid"] == 123 and calls.count("bootstrap") == 2
    assert not sbc.manage_service("uninstall")["installed"] and not sbc.PLIST.exists()


def test_managed_service_refuses_an_unrelated_listener(monkeypatch, tmp_path):
    sbc = load_sbc()
    monkeypatch.setattr(sbc, "PLIST", tmp_path / "agent.plist")
    monkeypatch.setattr(sbc, "DEFAULT_BRIDGE", sbc.LOCAL_BRIDGE)
    monkeypatch.setattr(sbc.sys, "platform", "darwin")
    monkeypatch.setattr(sbc.os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(sbc, "service_state", lambda: {"installed": False, "loaded": False})
    monkeypatch.setattr(sbc.socket.socket, "connect_ex", lambda *a: 0)
    assert "非受管" in sbc.manage_service("install")["error"]
    assert not sbc.PLIST.exists()


def test_doctor_preserves_fields_and_reports_version_drift(monkeypatch, capsys):
    sbc = load_sbc()
    raw = {"ok": True, "bridge": {"pendingCmds": 0}, "extension": {"online": True, "version": "0.2.3"}}
    monkeypatch.setattr(sbc, "http_json", lambda *a, **kw: raw.copy())
    assert sbc.cmd_doctor(None) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["diagnosis"] == "version_mismatch"
    assert report["extension"] == raw["extension"]
    assert report["expectedVersion"] == json.loads((ROOT / "extension/manifest.json").read_text())["version"]


def test_recover_uses_managed_service_when_unreachable(monkeypatch, tmp_path, capsys):
    sbc = load_sbc()
    calls = []
    monkeypatch.setattr(sbc, "PLIST", tmp_path)
    monkeypatch.setattr(sbc, "DEFAULT_BRIDGE", sbc.LOCAL_BRIDGE)
    monkeypatch.setattr(sbc.sys, "platform", "darwin")
    monkeypatch.setattr(sbc, "http_json", lambda *a, **kw: {"ok": False})
    monkeypatch.setattr(sbc, "manage_service", lambda action: calls.append(action) or {"ok": True})
    monkeypatch.setattr(sbc, "wait_doctor", lambda seconds: {"diagnosis": "ready", "expectedVersion": "0.2.4"})
    assert sbc.cmd_recover(None) == 0
    assert calls == ["start"]
    assert json.loads(capsys.readouterr().out)["initial"] == "bridge_unreachable"


def test_recover_does_not_interrupt_live_command_or_replay_when_silent(monkeypatch, capsys):
    sbc = load_sbc()
    for status in ("executing", "sw_silent"):
        raw = {"ok": True, "extension": {"online": status == "executing", "status": status}}
        calls = []
        monkeypatch.setattr(sbc, "http_json", lambda method, path, **kw: calls.append(method) or raw.copy())
        monkeypatch.setattr(sbc, "wait_doctor", lambda seconds: sbc.diagnose())
        assert sbc.cmd_recover(None) == int(status == "sw_silent")
        result = json.loads(capsys.readouterr().out)
        assert result["diagnosis"] == status and set(calls) == {"GET"}
        if status == "sw_silent":
            assert "chrome://extensions" in result["hint"]


def test_recover_stalled_command_uses_control_path(monkeypatch, capsys):
    sbc = load_sbc()
    calls = []
    def http(method, path, *args, **kw):
        calls.append(path)
        return {"ok": True, "extension": {"online": True, "status": "command_stuck",
                                         "instanceId": "worker", "generation": 1}}
    monkeypatch.setattr(sbc, "http_json", http)
    monkeypatch.setattr(sbc, "wait_doctor", lambda *a, **kw: {"diagnosis": "ready", "expectedVersion": "0.2.4"})
    assert sbc.cmd_recover(None) == 0
    assert calls == ["/doctor", "/recover"]
    assert json.loads(capsys.readouterr().out)["actions"] == ["wake_worker"]


def test_recover_confirms_new_version_after_reload(monkeypatch, capsys):
    sbc = load_sbc()
    versions = iter(["0.2.3", "0.2.4"])
    calls = []
    def http(method, path, *args, **kw):
        if method == "POST":
            calls.append(args[0]["type"])
            return {"ok": True}
        return {"ok": True, "bridge": {"pendingCmds": 0}, "extension": {"online": True, "version": next(versions)}}
    monkeypatch.setattr(sbc, "http_json", http)
    assert sbc.cmd_recover(None) == 0
    assert calls == ["reloadExtension"]
    assert json.loads(capsys.readouterr().out)["version"] == "0.2.4"


def test_command_deadline_preserves_wait_result_margin(monkeypatch):
    sbc = load_sbc()
    monkeypatch.setattr(sbc, "http_json", lambda method, path, body, timeout: body)
    body = sbc.run_cmd("waitFor", {"timeoutMs": 15000}, timeout_ms=17000)
    assert body["timeoutMs"] == 17000 and body["params"]["timeoutMs"] == 15000


def test_doctor_waits_on_launchagent_cold_start(monkeypatch, capsys):
    sbc = load_sbc()
    replies = iter([
        {"ok": True, "bridge": {"uptimeSec": 0}, "extension": {"online": False}},
        {"ok": True, "bridge": {"uptimeSec": 1}, "extension": {"online": True, "status": "ready"}},
    ])
    monkeypatch.setattr(sbc, "http_json", lambda *a, **kw: next(replies))
    assert sbc.cmd_doctor(None) == 0
    assert json.loads(capsys.readouterr().out)["diagnosis"] == "ready"
