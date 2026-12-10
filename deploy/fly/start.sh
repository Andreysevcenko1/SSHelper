#!/bin/sh
set -eu

if [ ! -f /data/.sshelper-ready ]; then
    echo "Waiting for database transfer and manual cutover."
    while [ ! -f /data/.sshelper-ready ]; do
        sleep 10
    done
fi

python - <<'PY'
import sqlite3
from pathlib import Path

db = Path("/data/sshelper.db")
if not db.is_file():
    raise SystemExit("ERROR: migrated database is missing; refusing to start.")
with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
    if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise SystemExit("ERROR: migrated database failed quick_check.")
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    if not {"searches", "group_searches", "broadcast_sent"}.issubset(tables):
        raise SystemExit("ERROR: migrated database is missing required tables.")
PY

exec python /app/supervisor.py
