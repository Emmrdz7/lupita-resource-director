"""Detached read-only provider telemetry; the footer never waits for network."""
from __future__ import annotations
import concurrent.futures
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from datetime import datetime, timezone

INTERVAL_SECONDS = 900
LOCK_SECONDS = 120


def read(path):
    try:
        row = json.loads(Path(path).read_text(encoding='utf-8-sig'))
        return row if isinstance(row, dict) else {}
    except (OSError, ValueError):
        return {}


def schedule(root, *, now=None, spawn=None):
    """Atomic pre-spawn claim, shared by every CLI; no provider calls here."""
    if os.environ.get('AI_CONTROL_DISABLE_RESOURCE_REFRESH') == '1':
        return False
    root = Path(root)
    now = time.time() if now is None else now
    lock = root/'runtime/resource-windows-refresh.lock'
    attempt = root/'runtime/resource-windows-refresh.attempt'
    try:
        if attempt.exists() and 0 <= now-attempt.stat().st_mtime < INTERVAL_SECONDS:
            return False
        lock.parent.mkdir(parents=True, exist_ok=True)
        if lock.exists() and now-lock.stat().st_mtime > LOCK_SECONDS:
            lock.unlink()
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except OSError:
        return False
    try:
        attempt.touch()
        (spawn or subprocess.Popen)(
            [sys.executable, '-B', str(Path(__file__).resolve()), '--claimed', str(root)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return True
    except OSError:
        lock.unlink(missing_ok=True)
        return False


def collector_module(root):
    """Reuse established read-only /usage and Codex metadata RPC collectors."""
    directory = Path(root)/'statusline/rpm-v3'
    sys.path.insert(0, str(directory))
    os.environ['AI_CONTROL_ROOT'] = str(root)
    spec = importlib.util.spec_from_file_location('_lupita_readonly_quota_collectors', directory/'refresh_resources.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def collect_updates(root, collectors):
    """Retired accounts are not even queried; no model turn or login is run."""
    accounts = read(Path(root)/'config/codex-accounts.json').get('accounts', {})
    accounts = accounts if isinstance(accounts, dict) else {}
    jobs = {'antigravity': collectors.collect_antigravity}
    for name in ('personal', 'enterprise', 'enterprise_standard'):
        row = accounts.get(name, {})
        if isinstance(row, dict) and row.get('enabled') is True:
            jobs['openai_'+name] = lambda account=name: collectors.collect_codex_account(account)
    updates = {}
    attempt = datetime.now(timezone.utc).isoformat()
    # Collector protocol budgets: AGY <=25s; Codex <=8s per metadata snapshot.
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as executor:
        pending = {executor.submit(callback): key for key, callback in jobs.items()}
        for future in concurrent.futures.as_completed(pending):
            key = pending[future]
            try:
                result = future.result()
                if not isinstance(result, dict):
                    raise ValueError('invalid_metadata')
                updates[key] = result
            except Exception as error:
                # Never store raw provider output, credentials or account claims.
                updates[key] = {'refresh_error': type(error).__name__, 'last_attempt_at': attempt}
    return attempt, updates


def refresh(root, collectors=None):
    root = Path(root)
    path = root/'runtime/resource-windows.json'
    attempt, updates = collect_updates(root, collectors or collector_module(root))
    # Re-read after network completion: keep newer unrelated provider updates.
    cache = read(path)
    providers = cache.get('providers', {})
    providers = providers if isinstance(providers, dict) else {}
    for key, row in updates.items():
        if row.get('refresh_error'):
            previous = providers.get(key, {})
            providers[key] = {**(previous if isinstance(previous, dict) else {}), **row}
        else:
            providers[key] = row
    cache.update(schema_version=2, last_attempt_at=attempt, providers=providers)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name+'.'+str(os.getpid())+'.tmp')
    try:
        temporary.write_text(json.dumps(cache, indent=2)+'\n', encoding='utf-8')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return updates


def main():
    if len(sys.argv) != 3 or sys.argv[1] != '--claimed':
        return 2
    root = Path(sys.argv[2])
    try:
        refresh(root)
        return 0
    finally:
        (root/'runtime/resource-windows-refresh.lock').unlink(missing_ok=True)


if __name__ == '__main__':
    raise SystemExit(main())
