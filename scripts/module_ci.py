"""Same offline build gate locally and in CI; no provider or desktop login."""
from pathlib import Path
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import tomllib
import zipfile


def source_digest(root):
    """Content identity survives a metadata-only commit after a verified build."""
    paths = [root/'pyproject.toml']
    for folder in ('src', 'tests', 'templates', 'scripts'):
        if (root/folder).exists():
            paths += [p for p in (root/folder).rglob('*') if p.is_file() and
                      not any(part in {'__pycache__', '.pytest_cache', 'build', 'dist', '.artifacts'} or part.endswith('.egg-info') for part in p.parts) and p.suffix not in {'.pyc', '.pyo'}]
    result = hashlib.sha256()
    for path in sorted(paths):
        result.update(path.relative_to(root).as_posix().encode())
        result.update(hashlib.sha256(path.read_bytes()).digest())
    return result.hexdigest()


def command(args, root, env, log):
    result = subprocess.run(args, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
    if result.returncode:
        raise RuntimeError(f"Command failed ({result.returncode}); see {log.name}: {args[:4]}")


def verify_wheel(path):
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            parts = Path(name).parts
            if ('..' in parts or name.startswith(('/', '\\')) or
                    any(p.lower() in {'secrets', '.git', '.lupita-state', '__pycache__'} for p in parts) or
                    name.lower().endswith(('.db', '.sqlite', '.sqlite3', '.dpapi')) or
                    Path(name).name.lower() in {'auth.json', '.env', 'cookies.json'}):
                raise ValueError(f"Runtime/private file in wheel: {name}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo', type=Path, default=Path.cwd())
    parser.add_argument('--skip-tests', action='store_true', help='Rebuild only after an accepted test run')
    args = parser.parse_args()
    root = args.repo.resolve()
    metadata = tomllib.loads((root / 'pyproject.toml').read_text(encoding='utf-8'))['project']
    output = root / '.artifacts'
    output.mkdir(exist_ok=True)
    started = time.monotonic()
    identity = source_digest(root)
    if args.skip_tests:
        prior = json.loads((output/'build-receipt.json').read_text(encoding='utf-8'))
        if prior.get('source_sha256') != identity or prior.get('tests') != 'passed':
            raise ValueError('Cannot reuse tests: source/tests/templates changed or no passed receipt exists')
        if hashlib.sha256((output/'tests.log').read_bytes()).hexdigest()!=prior.get('test_log_sha256'):
            raise ValueError('Cannot reuse tests: preserved test evidence missing or changed')
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1',
               PYTHONPATH=str(root / 'src'))
    for key in list(env):
        if key.startswith(('AI_CONTROL_', 'LUPITA_')):
            env.pop(key)
    for path in (root / 'src').rglob('*.py'):
        compile(path.read_bytes(), str(path), 'exec')
    if not args.skip_tests:
        with (output/'tests.log').open('w',encoding='utf-8') as log:
            command([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_*.py'], root, env, log)
    with (output/'build.log').open('w',encoding='utf-8') as log:
        command([sys.executable, '-m', 'build', '--wheel', '--no-isolation', '--outdir', str(output)], root, env, log)
    (output/'ci.log').write_bytes((output/'tests.log').read_bytes()+b'\n'+(output/'build.log').read_bytes())
    if source_digest(root)!=identity:
        raise ValueError('Source changed during verification; no release receipt produced')
    wheels = []
    wheel_prefix = metadata['name'].replace('-', '_') + '-' + metadata['version'] + '-'
    for path in output.glob(wheel_prefix + '*.whl'):
        verify_wheel(path)
        wheels.append({'file': path.name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    if not wheels:
        raise RuntimeError('Build produced no wheel')
    git = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=root, capture_output=True, text=True)
    dirty = subprocess.run(['git', 'status', '--porcelain'], cwd=root, capture_output=True, text=True)
    receipt = {'schema_version': 1, 'module': metadata['name'], 'version': metadata['version'],
               'source_commit': git.stdout.strip() if git.returncode == 0 else None,
               'source_dirty': bool(dirty.stdout.strip()), 'tests': 'passed',
               'tests_reused': args.skip_tests, 'source_sha256': identity,
               'test_log_sha256':hashlib.sha256((output/'tests.log').read_bytes()).hexdigest(),
               'duration_seconds': round(time.monotonic()-started, 2), 'wheels': wheels,
               'provider_acceptance': 'not_run'}
    (output / 'build-receipt.json').write_text(json.dumps(receipt, indent=2)+'\n', encoding='utf-8')
    print(json.dumps(receipt, indent=2))


if __name__ == '__main__':
    main()
