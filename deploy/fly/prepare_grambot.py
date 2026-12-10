"""Create a private configuration and SQLite snapshot from the running Gram bot."""
import ast
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys


GRAM_REVISION = "13f25f0623f1aab9d9164be0ccd7a82630991893"


def setting_names(config_source):
    names = {"LOG_LEVEL", "TZ"}
    for node in ast.walk(ast.parse(config_source)):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        function = node.func
        is_setting = (
            isinstance(function, ast.Name) and function.id.startswith("_env_")
        ) or (
            isinstance(function, ast.Attribute)
            and isinstance(function.value, ast.Name)
            and function.value.id == "os"
            and function.attr == "getenv"
        )
        if is_setting and isinstance(node.args[0], ast.Constant):
            name = node.args[0].value
            if isinstance(name, str):
                names.add(name)
    return names


def main(pid, output_dir):
    if pid <= 0 or not output_dir.is_dir():
        raise ValueError("A running Gram process and output directory are required")
    workdir = Path(f"/proc/{pid}/cwd").resolve(strict=True)
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=workdir, text=True
    ).strip()
    changes = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=no"], cwd=workdir
    )
    if revision != GRAM_REVISION or changes:
        raise ValueError("Gram source revision differs or has tracked changes")

    raw = Path(f"/proc/{pid}/environ").read_bytes()
    env = dict(item.split(b"=", 1) for item in raw.split(b"\0") if b"=" in item)
    os.environ.clear()
    os.environ.update({os.fsdecode(k): os.fsdecode(v) for k, v in env.items()})
    os.chdir(workdir)
    sys.path.insert(0, str(workdir))
    sys.dont_write_bytecode = True
    from grambot.config import Settings

    settings = Settings.from_env()
    source = Path(settings.database_path).resolve()
    if source != workdir / "grambot.db" or not source.is_file():
        raise ValueError("Gram database path differs from the verified path")
    if not settings.telegram_bot_token:
        raise ValueError("Gram Telegram token is missing")

    names = setting_names((workdir / "grambot/config.py").read_text(encoding="utf-8"))
    config = {name: os.environ[name] for name in names if name in os.environ}
    target = output_dir / "grambot.db"
    if target.exists():
        raise ValueError("Snapshot already exists")
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as src:
        with sqlite3.connect(target) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Gram database snapshot failed quick_check")
            tables = {r[0] for r in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            if not {"seen_items", "clusters", "kv"}.issubset(tables):
                raise ValueError("Gram database snapshot is missing required tables")

    config_path = output_dir / "grambot-config.json"
    fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(config, file, ensure_ascii=False)
    print("Gram configuration and verified preview database prepared.")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Usage: prepare_grambot.py PID OUTPUT_DIR")
    main(int(sys.argv[1]), Path(sys.argv[2]).resolve())
