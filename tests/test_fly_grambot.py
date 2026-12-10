import importlib.util
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time

import pytest


SUPERVISOR = Path(__file__).resolve().parents[1] / "deploy/fly/supervisor.py"
spec = importlib.util.spec_from_file_location("fly_supervisor", SUPERVISOR)
supervisor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(supervisor)


def gram_database(path):
    with sqlite3.connect(path) as conn:
        for table in ("seen_items", "clusters", "kv"):
            conn.execute(f"CREATE TABLE {table} (id INTEGER)")


def test_gram_environment_is_isolated_and_requires_valid_database(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    database = tmp_path / "grambot.db"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "sshelper-token")
    monkeypatch.setenv("SSHELPER_ONLY", "not-for-gram")
    config.write_text(json.dumps({
        "TELEGRAM_BOT_TOKEN": "gram-token",
        "POLL_INTERVAL_SECONDS": "90",
        "PYTHONPATH": "/old/server",
        "DATABASE_PATH": "/old/server/grambot.db",
    }))
    with pytest.raises(ValueError, match="missing"):
        supervisor.gram_environment(config, database)
    gram_database(database)
    env = supervisor.gram_environment(config, database)
    assert env["TELEGRAM_BOT_TOKEN"] == "gram-token"
    assert env["POLL_INTERVAL_SECONDS"] == "90"
    assert env["DATABASE_PATH"] == str(database)
    assert "SSHELPER_ONLY" not in env
    assert "PYTHONPATH" not in env

    config.write_text(json.dumps({"TELEGRAM_BOT_TOKEN": "sshelper-token"}))
    with pytest.raises(ValueError, match="identical"):
        supervisor.gram_environment(config, database)

    config.write_text(json.dumps({"TELEGRAM_BOT_TOKEN": "gram-token"}))
    with sqlite3.connect(database) as conn:
        conn.execute("DROP TABLE kv")
    with pytest.raises(ValueError, match="required tables"):
        supervisor.gram_environment(config, database)


def test_gram_setting_names_include_helpers_and_getenv():
    path = SUPERVISOR.parent / "prepare_grambot.py"
    prepare_spec = importlib.util.spec_from_file_location("prepare_grambot", path)
    prepare = importlib.util.module_from_spec(prepare_spec)
    prepare_spec.loader.exec_module(prepare)
    names = prepare.setting_names(
        'x = os.getenv("TELEGRAM_BOT_TOKEN")\n'
        'y = _env_int("POLL_INTERVAL_SECONDS", 60)\n'
        'z = _env_bool("ENABLE_COMMANDS", True)\n'
    )
    assert {"TELEGRAM_BOT_TOKEN", "POLL_INTERVAL_SECONDS", "ENABLE_COMMANDS"} <= names


def test_gram_gate_starts_and_stops_bot_without_stopping_sshelper(tmp_path):
    app = tmp_path / "app"
    package = app / "app"
    gram = tmp_path / "gram"
    data = tmp_path / "data"
    package.mkdir(parents=True)
    gram.mkdir()
    data.mkdir()
    (package / "__init__.py").write_text("")
    (package / "main.py").write_text("import time\ntime.sleep(60)\n")
    (gram / "main.py").write_text(
        "import os, pathlib, signal, time\n"
        "p = pathlib.Path(os.environ['DATABASE_PATH']).parent\n"
        "(p / 'started').write_text(os.environ['TELEGRAM_BOT_TOKEN'])\n"
        "def stop(*args):\n"
        "    (p / 'stopped').touch()\n"
        "    raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "while True: time.sleep(0.1)\n"
    )
    gram_database(data / "grambot.db")
    (data / "grambot-config.json").write_text(
        json.dumps({"TELEGRAM_BOT_TOKEN": "gram-token"})
    )
    runner = (
        "import importlib.util, pathlib, sys\n"
        f"s = importlib.util.spec_from_file_location('sup', {str(SUPERVISOR)!r})\n"
        "m = importlib.util.module_from_spec(s); s.loader.exec_module(m)\n"
        f"m.DATA = pathlib.Path({str(data)!r}); m.APP_DIR = pathlib.Path({str(app)!r})\n"
        f"m.GRAM_DIR = pathlib.Path({str(gram)!r}); m.GRAM_PYTHON = sys.executable\n"
        "m.TICK_SECONDS = 0.05; m.RETRY_SECONDS = 0.1\n"
        "sys.exit(m.main())\n"
    )
    env = {**os.environ, "TELEGRAM_BOT_TOKEN": "sshelper-token"}
    process = subprocess.Popen([sys.executable, "-c", runner], env=env)

    def wait_for(path):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not path.exists():
            assert process.poll() is None
            time.sleep(0.02)
        assert path.exists()

    try:
        time.sleep(0.2)
        assert not (data / "started").exists()
        (data / ".grambot-ready").touch()
        wait_for(data / "started")
        assert (data / "started").read_text() == "gram-token"
        (data / ".grambot-ready").unlink()
        wait_for(data / "stopped")
        assert process.poll() is None
    finally:
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=5)
    assert process.returncode == 0
