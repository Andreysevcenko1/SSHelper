"""Keep SSHelper and the separately configured, opt-in Gram bot running."""
import json
import logging
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time


LOG = logging.getLogger("fly-supervisor")
DATA = Path("/data")
APP_DIR = Path("/app")
GRAM_DIR = Path("/opt/grambot")
GRAM_PYTHON = "/opt/grambot-venv/bin/python"
RETRY_SECONDS = 30
TICK_SECONDS = 2


def gram_environment(config_path, database_path):
    with config_path.open(encoding="utf-8") as file:
        config = json.load(file)
    if not isinstance(config, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        or not key or "=" in key or "\0" in key or "\0" in value
        for key, value in config.items()
    ):
        raise ValueError("invalid Gram configuration")
    token = config.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or token == os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        raise ValueError("Gram token missing or identical to SSHelper token")
    if not database_path.is_file():
        raise ValueError("Gram database is missing")
    with sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True) as conn:
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Gram database failed quick_check")
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if not {"seen_items", "clusters", "kv"}.issubset(tables):
            raise ValueError("Gram database is missing required tables")

    env = dict(config)
    for key in ("PYTHONPATH", "PYTHONHOME", "LD_PRELOAD", "LD_LIBRARY_PATH"):
        env.pop(key, None)
    env.update({
        "PATH": "/opt/grambot-venv/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(GRAM_DIR),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "DATABASE_PATH": str(database_path),
        "HEARTBEAT_PATH": str(DATA / "grambot.heartbeat"),
        "LOG_FILE": "",
    })
    return env


def stop_processes(*processes):
    alive = [p for p in processes if p is not None and p.poll() is None]
    for process in alive:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 20
    for process in alive:
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            LOG.error("Process did not stop in time; killing it")
            try:
                process.kill()
            except ProcessLookupError:
                pass
            process.wait()


def main():
    logging.basicConfig(level=logging.INFO)
    stopping = False

    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    sshelper = subprocess.Popen([sys.executable, "-m", "app.main"], cwd=APP_DIR)
    gram = None
    next_attempt = 0.0
    try:
        while not stopping and sshelper.poll() is None:
            ready = (DATA / ".grambot-ready").is_file()
            if not ready and gram is not None:
                LOG.info("Gram gate closed; stopping Gram")
                stop_processes(gram)
                gram = None
            if ready and gram is not None and gram.poll() is not None:
                LOG.error("Gram exited with status %s", gram.returncode)
                gram = None
                next_attempt = time.monotonic() + RETRY_SECONDS
            if ready and gram is None and time.monotonic() >= next_attempt:
                try:
                    env = gram_environment(DATA / "grambot-config.json", DATA / "grambot.db")
                    gram = subprocess.Popen(
                        [GRAM_PYTHON, "main.py", "--no-supervise"],
                        cwd=GRAM_DIR,
                        env=env,
                    )
                    LOG.info("Gram started")
                except (OSError, ValueError, sqlite3.Error) as exc:
                    LOG.error("Gram startup failed (%s)", type(exc).__name__)
                next_attempt = time.monotonic() + RETRY_SECONDS
            time.sleep(TICK_SECONDS)
    finally:
        stop_processes(gram, sshelper)
    return sshelper.returncode if not stopping else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--check-gram"]:
        gram_environment(DATA / "grambot-config.json", DATA / "grambot.db")
        print("Gram configuration and database OK")
    elif len(sys.argv) == 1:
        sys.exit(main())
    else:
        raise SystemExit("Unknown argument")
