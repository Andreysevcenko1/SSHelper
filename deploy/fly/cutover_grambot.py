"""Migrate the running Google-hosted Gram bot to the existing Fly machine."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid


HOME = Path.home()
FLY = str(HOME / ".fly/bin/fly")
APP = "evergreen-water-010"
MACHINE = "7847053b3d0958"
STAGE = HOME / "sshelper-backups/gram-fly.5kQgnc"
BUILD = HOME / "sshelper-fly-build"
GRAM_DB = HOME / "grambot/grambot.db"
MARKER = "GRAM_CUTOVER_COMMAND_FINISHED"
stop_attempted = False


def command(args, timeout=60, capture=True):
    try:
        result = subprocess.run(
            args, timeout=timeout, text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
        )
        return result.returncode, result.stdout or ""
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        return 124, output


def require(args, timeout=60, capture=True):
    code, output = command(args, timeout=timeout, capture=capture)
    if code != 0:
        raise RuntimeError(f"Command failed: {args[0]} (exit {code})")
    return output


def ssh(code, timeout=40):
    source = code + f"\nprint({MARKER!r}, flush=True)\n"
    encoded = base64.b64encode(source.encode()).decode()
    remote = "python -c " + shlex.quote(
        f"exec(__import__('base64').b64decode({encoded!r}))"
    )
    status, output = command(
        [FLY, "ssh", "console", "--app", APP, "--machine", MACHINE,
         "--command", remote],
        timeout=timeout,
    )
    lines = output.splitlines()
    if status not in (0, 124) or MARKER not in lines:
        raise RuntimeError(f"Fly SSH operation could not be confirmed (exit {status})")
    return [line for line in lines if line != MARKER]


def digest(path):
    hasher = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def service_active(service):
    code, output = command(["systemctl", "is-active", service])
    return code == 0 and output.strip() == "active"


def service_stopped(service):
    output = require(["systemctl", "show", service, "-p", "ActiveState", "--value"])
    pid = require(["systemctl", "show", service, "-p", "MainPID", "--value"])
    return output.strip() == "inactive" and pid.strip() == "0"


def service_disabled(service):
    _code, output = command(["systemctl", "is-enabled", service])
    return output.strip() in {"disabled", "masked"}


def ensure_google_sshelper_stopped():
    if service_active("sshelper.service"):
        require(["sudo", "-n", "systemctl", "stop", "sshelper.service"], timeout=90)
    if not service_stopped("sshelper.service"):
        raise RuntimeError("Could not confirm Google SSHelper is stopped")
    if not service_disabled("sshelper.service"):
        require(["sudo", "-n", "systemctl", "disable", "sshelper.service"], timeout=90)
    if not service_disabled("sshelper.service"):
        raise RuntimeError("Could not confirm Google SSHelper is disabled")


def fly_runtime_check(gram_ready):
    gram_check = "assert gram" if gram_ready else "assert not gram"
    ssh(f"""
import json, urllib.error, urllib.request
from pathlib import Path
commands = []
for proc in Path('/proc').glob('[0-9]*/cmdline'):
    try:
        commands.append((proc.parent.name, proc.read_bytes().split(b'\\0')))
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        pass
assert any(b'/app/supervisor.py' in c for _, c in commands)
assert any(b'-m' in c and b'app.main' in c for _, c in commands)
gram = any(len(c) > 1 and c[0] == b'/opt/grambot-venv/bin/python' and c[1] == b'main.py' for _, c in commands)
{gram_check}
config = json.loads((Path('/data')/'grambot-config.json').read_text())
supervisor_pid = next(pid for pid, c in commands if b'/app/supervisor.py' in c)
with open('/proc/' + supervisor_pid + '/environ', 'rb') as f:
    main_env = dict(x.split(b'=', 1) for x in f.read().split(b'\\0') if b'=' in x)
ss_token = main_env.get(b'TELEGRAM_BOT_TOKEN', b'').decode()
gram_token = config['TELEGRAM_BOT_TOKEN']
assert ss_token and gram_token and ss_token != gram_token
ids = []
for token in (ss_token, gram_token):
    url = 'https://api.telegram.org/bot' + token + '/getMe'
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            result = json.load(response)
    except (urllib.error.URLError, ValueError, OSError):
        raise RuntimeError('Telegram authentication check failed') from None
    assert result.get('ok') and result.get('result', {{}}).get('id')
    ids.append(result['result']['id'])
assert ids[0] != ids[1]
if gram:
    d = Path('/data')
    gate = d/'.grambot-ready'
    heartbeat = d/'grambot.heartbeat'
    assert gate.is_file() and heartbeat.is_file()
    assert heartbeat.stat().st_mtime >= gate.stat().st_mtime
""")


def make_final_snapshot(destination):
    if not GRAM_DB.is_file():
        raise RuntimeError("Original Gram database is missing")
    with sqlite3.connect(GRAM_DB.as_uri() + "?mode=ro", uri=True) as src:
        with sqlite3.connect(destination) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("Final Gram database failed quick_check")
            tables = {r[0] for r in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            if not {"seen_items", "clusters", "kv"}.issubset(tables):
                raise RuntimeError("Final Gram database is missing required tables")


def main(resume=False):
    global stop_attempted
    os.umask(0o077)
    os.chdir(BUILD)
    base = "02191f812f1a2c8bf27dedd10b02a0270486a4fe"
    require(["git", "merge-base", "--is-ancestor", base, "HEAD"])
    require([
        "git", "diff", "--quiet", base, "HEAD", "--", ".dockerignore", "fly.toml",
        "requirements.txt", "app/", "deploy/fly/Dockerfile", "deploy/fly/start.sh",
        "deploy/fly/supervisor.py", "deploy/fly/prepare_grambot.py",
    ])
    if require(["git", "status", "--porcelain", "--untracked-files=no"]).strip():
        raise RuntimeError("Deployment checkout has tracked changes")
    if not service_active("grambot.service"):
        raise RuntimeError("Expected Gram active on Google")
    require(["sudo", "-n", "true"])
    machine_ids = require([FLY, "machine", "list", "--app", APP, "--quiet"]).split()
    if machine_ids != [MACHINE]:
        raise RuntimeError("Fly app does not have exactly the expected machine")

    preview = STAGE / "grambot.db"
    config = STAGE / "grambot-config.json"
    preview_hash, config_hash = digest(preview), digest(config)
    ssh(f"""
from pathlib import Path
import hashlib
d = Path('/data')
assert (d/'.sshelper-ready').is_file() and not (d/'.grambot-ready').exists()
assert hashlib.sha256((d/'grambot.db').read_bytes()).hexdigest() == {preview_hash!r}
assert hashlib.sha256((d/'grambot-config.json').read_bytes()).hexdigest() == {config_hash!r}
""")

    work = Path(tempfile.mkdtemp(prefix="gram-cutover.", dir=HOME / "sshelper-backups"))
    pid = require(["systemctl", "show", "grambot.service", "-p", "MainPID", "--value"]).strip()
    require([sys.executable, str(BUILD / "deploy/fly/prepare_grambot.py"), pid, str(work)])
    if json.loads(config.read_text()) != json.loads((work / "grambot-config.json").read_text()):
        raise RuntimeError("Gram settings changed since staging")

    if resume:
        print("Проверяем уже развёрнутую машину Fly; повторного deploy не будет.", flush=True)
    else:
        print("Обновляем Fly; SSHelper ненадолго перезапустится.", flush=True)
        require(
            [FLY, "deploy", "--app", APP, "--config", "fly.toml", "--ha=false",
             "--remote-only", "--update-only"],
            timeout=900, capture=False,
        )
    if require([FLY, "machine", "list", "--app", APP, "--quiet"]).split() != [MACHINE]:
        raise RuntimeError("Fly machine count changed during deployment")
    ssh("""
from pathlib import Path
import importlib.util
d = Path('/data')
assert not (d/'.grambot-ready').exists()
s = importlib.util.spec_from_file_location('supervisor', '/app/supervisor.py')
m = importlib.util.module_from_spec(s)
s.loader.exec_module(m)
m.gram_environment(d/'grambot-config.json', d/'grambot.db')
assert Path(m.GRAM_PYTHON).is_file()
import json, urllib.error, urllib.request
config = json.loads((d/'grambot-config.json').read_text())
assert config.get('TELEGRAM_CHAT_ID', '').strip()
try:
    with urllib.request.urlopen('https://api.telegram.org/bot' + config['TELEGRAM_BOT_TOKEN'] + '/getMe', timeout=15) as response:
        assert json.load(response).get('ok') is True
except (urllib.error.URLError, ValueError, OSError):
    raise RuntimeError('Gram Telegram authentication failed') from None
""")
    fly_runtime_check(gram_ready=False)
    ensure_google_sshelper_stopped()
    if not service_active("grambot.service"):
        raise RuntimeError("Gram is no longer active on Google")

    print("Останавливаем Gram на Google и сохраняем финальную копию.", flush=True)
    stop_attempted = True
    require(["sudo", "-n", "systemctl", "stop", "grambot.service"], timeout=90)
    if not service_stopped("grambot.service"):
        raise RuntimeError("Could not confirm Gram stopped on Google")
    require(["sudo", "-n", "systemctl", "disable", "grambot.service"], timeout=90)
    if not service_disabled("grambot.service"):
        raise RuntimeError("Could not confirm Gram is disabled on Google")
    final = work / "final.db"
    make_final_snapshot(final)
    final_hash = digest(final)
    suffix = uuid.uuid4().hex
    remote_final = f"/data/grambot-final-{suffix}.db"
    code, _output = command(
        [FLY, "ssh", "sftp", "put", str(final), remote_final, "--mode", "0600",
         "--app", APP, "--machine", MACHINE], timeout=120
    )
    if code not in (0, 124):
        raise RuntimeError(f"Final database upload failed (exit {code})")
    ssh(f"""
from pathlib import Path
import hashlib, os
d = Path('/data')
old = d/'grambot.db'
new = Path({remote_final!r})
assert not (d/'.grambot-ready').exists()
assert not (d/'grambot.db-wal').exists() and not (d/'grambot.db-shm').exists()
assert hashlib.sha256(old.read_bytes()).hexdigest() == {preview_hash!r}
assert hashlib.sha256(new.read_bytes()).hexdigest() == {final_hash!r}
os.link(old, d/{('grambot-preview-' + suffix + '.db')!r})
os.replace(new, old)
""")
    if not service_stopped("grambot.service"):
        raise RuntimeError("Google Gram unexpectedly started; refusing activation")
    print("Запускаем Gram на Fly.", flush=True)
    started_at = time.time()
    ssh("""
from pathlib import Path
import os
d = Path('/data')
assert (d/'grambot.db').is_file()
fd = os.open(d/'.grambot-ready', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
os.close(fd)
""")
    ssh("""
from pathlib import Path
import time
d = Path('/data')
gate = d/'.grambot-ready'
heartbeat = d/'grambot.heartbeat'
deadline = time.monotonic() + 120
while time.monotonic() < deadline:
    commands = []
    for proc in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            commands.append(proc.read_bytes().split(b'\\0'))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            pass
    gram = any(len(c) > 1 and c[0] == b'/opt/grambot-venv/bin/python' and c[1] == b'main.py' for c in commands)
    sshelper = any(b'-m' in c and b'app.main' in c for c in commands)
    if gram and sshelper and heartbeat.exists() and heartbeat.stat().st_mtime >= gate.stat().st_mtime:
        break
    time.sleep(2)
else:
    raise RuntimeError('No fresh Gram heartbeat')
""", timeout=140)
    fly_runtime_check(gram_ready=True)
    print("ГОТОВО: Gram на Fly, SSHelper на Fly, Gram на Google остановлен.", flush=True)
    print(f"Финальная резервная копия: {final}", flush=True)


if __name__ == "__main__":
    def interrupted(_signum, _frame):
        raise RuntimeError("Operation interrupted")

    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    try:
        if sys.argv[1:] not in ([], ["--resume"]):
            raise RuntimeError("Usage: cutover_grambot.py [--resume]")
        main(resume=sys.argv[1:] == ["--resume"])
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        print(f"ПЕРЕНОС ПРЕРВАН: {exc}", file=sys.stderr, flush=True)
        if stop_attempted:
            print(
                "Состояние Gram на Google и Fly может быть неопределённым. "
                "Не запускайте Gram повторно на Google до проверки Fly.",
                file=sys.stderr, flush=True,
            )
        else:
            print(
                "Gram на Google не останавливался. Состояние Fly после возможного "
                "развёртывания нужно проверить перед повтором.",
                file=sys.stderr, flush=True,
            )
        sys.exit(1)
