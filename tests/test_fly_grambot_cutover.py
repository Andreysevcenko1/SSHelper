import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "deploy/fly/cutover_grambot.py"
spec = importlib.util.spec_from_file_location("gram_cutover", SCRIPT)
cutover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cutover)


def test_ssh_accepts_only_confirmed_timeout(monkeypatch):
    monkeypatch.setattr(cutover, "command", lambda *a, **k: (124, cutover.MARKER + "\n"))
    assert cutover.ssh("pass") == []
    monkeypatch.setattr(cutover, "command", lambda *a, **k: (124, ""))
    with pytest.raises(RuntimeError, match="could not be confirmed"):
        cutover.ssh("pass")


@pytest.mark.parametrize(
    ("failure", "resume"),
    [(None, False), ("deploy", False), ("upload", False), (None, True)],
)
def test_cutover_stops_google_only_after_verified_deployment(tmp_path, monkeypatch, failure, resume):
    build = tmp_path / "build"
    stage = tmp_path / "stage"
    backups = tmp_path / "sshelper-backups"
    build.mkdir()
    stage.mkdir()
    backups.mkdir()
    config = {"TELEGRAM_BOT_TOKEN": "synthetic-token", "TELEGRAM_CHAT_ID": "synthetic-chat"}
    (stage / "grambot-config.json").write_text(json.dumps(config))
    (stage / "grambot.db").write_bytes(b"preview")
    database = tmp_path / "original.db"
    with sqlite3.connect(database) as conn:
        for table in ("seen_items", "clusters", "kv"):
            conn.execute(f"CREATE TABLE {table} (id INTEGER)")
    for name, value in {
        "HOME": tmp_path, "BUILD": build, "STAGE": stage, "GRAM_DB": database,
        "stop_attempted": False,
    }.items():
        monkeypatch.setattr(cutover, name, value)
    monkeypatch.chdir(tmp_path)
    events = []

    def fake_require(args, **kwargs):
        events.append(tuple(args))
        if args[:2] == ["git", "status"]:
            return ""
        if args[0] == cutover.FLY and args[1:3] == ["machine", "list"]:
            return cutover.MACHINE
        if args[:3] == ["systemctl", "show", "grambot.service"]:
            return "123"
        if args[0] == cutover.sys.executable:
            (Path(args[-1]) / "grambot-config.json").write_text(json.dumps(config))
        if args[0] == cutover.FLY and args[1] == "deploy" and failure == "deploy":
            raise RuntimeError("deployment failed")
        return ""

    def fake_ssh(source, **kwargs):
        compile(source, "<fly-ssh>", "exec")
        events.append(("ssh", "activate" if "os.O_EXCL" in source else "check"))
        return []

    monkeypatch.setattr(cutover, "require", fake_require)
    monkeypatch.setattr(cutover, "ssh", fake_ssh)
    monkeypatch.setattr(cutover, "service_active", lambda _: True)
    monkeypatch.setattr(cutover, "service_stopped", lambda _: True)
    monkeypatch.setattr(cutover, "service_disabled", lambda _: True)
    monkeypatch.setattr(
        cutover, "fly_runtime_check",
        lambda gram_ready: events.append(("runtime", gram_ready)),
    )
    monkeypatch.setattr(cutover, "command", lambda *a, **k: (1 if failure == "upload" else 0, ""))
    if failure == "deploy" and not resume:
        with pytest.raises(RuntimeError, match="deployment failed"):
            cutover.main()
        assert not cutover.stop_attempted
        assert not any(e[:4] == ("sudo", "-n", "systemctl", "stop") for e in events)
    elif failure == "upload":
        with pytest.raises(RuntimeError, match="upload failed"):
            cutover.main()
        assert cutover.stop_attempted
        assert ("ssh", "activate") not in events
    else:
        cutover.main(resume=resume)
        deployed = any(
            e[0] == cutover.FLY and len(e) > 1 and e[1] == "deploy"
            for e in events
        )
        assert deployed is (not resume)
        stop = next(i for i, e in enumerate(events) if e[:4] == ("sudo", "-n", "systemctl", "stop"))
        activate = events.index(("ssh", "activate"))
        assert events.index(("runtime", False)) < stop < activate
        assert events.index(("runtime", True)) > activate
        assert cutover.stop_attempted


def test_command_keeps_partial_output_on_timeout(monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 1, output=b"done\n")
    monkeypatch.setattr(cutover.subprocess, "run", timeout)
    assert cutover.command(["fly"], timeout=1) == (124, "done\n")


@pytest.mark.parametrize(("active", "disabled"), [(False, True), (False, False), (True, False)])
def test_google_sshelper_is_disabled_before_gram_cutover(monkeypatch, active, disabled):
    states = {"active": active, "disabled": disabled}
    calls = []

    def fake_active(service):
        assert service == "sshelper.service"
        return states["active"]

    def fake_stopped(service):
        assert service == "sshelper.service"
        return not states["active"]

    def fake_disabled(service):
        assert service == "sshelper.service"
        return states["disabled"]

    def fake_require(args, **kwargs):
        calls.append(args)
        if args[-2:] == ["stop", "sshelper.service"]:
            states["active"] = False
        if args[-2:] == ["disable", "sshelper.service"]:
            states["disabled"] = True
        return ""

    monkeypatch.setattr(cutover, "service_active", fake_active)
    monkeypatch.setattr(cutover, "service_stopped", fake_stopped)
    monkeypatch.setattr(cutover, "service_disabled", fake_disabled)
    monkeypatch.setattr(cutover, "require", fake_require)
    cutover.ensure_google_sshelper_stopped()
    assert not states["active"] and states["disabled"]
    assert any(call[-2:] == ["stop", "sshelper.service"] for call in calls) is active
    assert any(call[-2:] == ["disable", "sshelper.service"] for call in calls) is not disabled
