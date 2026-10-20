"""Review Git candidates without printing secret values or scanning client data."""
from pathlib import Path
import argparse
import json
import re
import subprocess

BLOCKED = {'.env', 'auth.json', 'cookies.json', 'credentials.json'}
FOLDERS = {'.lupita-state', '.venv', 'node_modules', 'secrets', '.vs', '__pycache__'}
SECRET_PATTERNS = [re.compile(rb'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----'),
                   re.compile(rb'\bgh[pousr]_[A-Za-z0-9]{30,}\b'),
                   re.compile(rb'\bsk-(?:proj-)?[A-Za-z0-9_-]{40,}\b')]


def inspect(root):
    names = subprocess.check_output(['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard'], cwd=root).decode().split('\0')
    failures = []
    files = sorted(set(filter(None, names)))
    for name in files:
        path = root / name
        if not path.is_file():
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            failures.append({'path': name, 'reason': 'linked source'})
            continue
        if (path.name.lower() in BLOCKED or FOLDERS.intersection(path.parts)
                or path.suffix.lower() in {'.db','.sqlite','.sqlite3','.dpapi'}):
            failures.append({'path': name, 'reason': 'runtime/private file'})
            continue
        if path.stat().st_size > 20_000_000:
            failures.append({'path': name, 'reason': 'large file needs explicit release packaging'})
            continue
        data = path.read_bytes()
        if any(pattern.search(data) for pattern in SECRET_PATTERNS):
            failures.append({'path': name, 'reason': 'possible literal credential; inspect locally'})
    return {'files_checked': len(files), 'failures': failures}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('repo', type=Path, nargs='?', default=Path.cwd())
    args = parser.parse_args()
    result = inspect(args.repo.resolve())
    print(json.dumps(result, indent=2))
    raise SystemExit(bool(result['failures']))
