"""Back up and publish the shared Bridge code without touching logins or jobs."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile


SOURCE = Path(__file__).resolve().parents[1]/'src/bridges/web_chat'
MUTABLE_CONFIGS = {'config.json','personal.json','rpminc.json','station.json','tcna.json','lupita.json','web-reasoning-advisors.json'}
REQUIRED_PAYLOAD = {'web_chat_worker.py', 'web_chat_bridge.py', 'research_worker.py', 'browser_transport.py',
    'browser_app_server.py', 'browser_account_menu.py', 'browser_source.py', 'browser_receipts.py', 'browser_diagnostics.py',
    'devtools_transport.py', 'devtools_service.py', 'devtools_worker.py', 'devtools_browser.py', 'devtools_receipts.py',
    'devtools_launcher.py', 'devtools_profile.py', 'project_browser.py',
    'Start-Bridge-Service.ps1', 'Install-Bridge-Autostart.ps1'}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def plain(path: Path) -> Path:
    if not path.is_absolute(): raise ValueError('Absolute paths are required')
    for item in (path, *path.parents):
        if item.exists() and (item.is_symlink() or getattr(item.lstat(),'st_file_attributes',0)&0x400):
            raise ValueError('Redirected paths are not supported')
    return path


def leaf(value: object) -> str:
    if not isinstance(value,str) or Path(value).name != value or '/' in value or '\\' in value or value in {'.','..'}:
        raise ValueError('Manifest paths must be plain root filenames')
    return value


def mutable_config(root: Path, name: str, data: bytes) -> bool:
    """Admit a new private client only when its current sealed project matches."""
    if name in MUTABLE_CONFIGS:
        return True
    project = name[:-5] if name.endswith('.json') else ''
    if (not re.fullmatch(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*', project)
            or len(project) > 48 or project in {'trr', 'therealreal', 'manifest'}):
        return False
    try:
        client = json.loads(data.decode('utf-8-sig'))
        scope = plain(root.parent / 'projects' / project)
        descriptor_path = plain(scope / 'project-descriptor.json')
        raw = descriptor_path.read_bytes()
        descriptor = json.loads(raw.decode('utf-8-sig'))
        binding = json.loads(plain(scope / 'controller-binding.json').read_text(encoding='utf-8-sig'))
        release_id = binding.get('release_id')
        if (not isinstance(release_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+', release_id)
                or release_id in {'.', '..'}):
            return False
        release = plain(scope / 'releases' / release_id)
        manifest_path = plain(release / 'release-manifest.json')
        manifest_raw = manifest_path.read_bytes()
        manifest = json.loads(manifest_raw.decode('utf-8-sig'))
        sealed = plain(release / 'project-descriptor.json').read_bytes()
        rows = [r for r in manifest.get('files', []) if isinstance(r, dict) and r.get('path') == 'project-descriptor.json']
        return (isinstance(client, dict) and client.get('allowed_projects') == [project]
                and client.get('workspace_root') == descriptor.get('root')
                and Path(descriptor.get('root', '')).is_absolute()
                and descriptor.get('id') == project and descriptor.get('schema') == 1
                and descriptor.get('control_root_ref') == str(root.parent)
                and descriptor.get('config_dir') == str(scope / 'config')
                and descriptor.get('private_release_id') == release_id
                and binding.get('schema') == 1 and binding.get('id') == project
                and binding.get('release_dir') == str(release)
                and binding.get('manifest_path') == str(manifest_path)
                and binding.get('manifest_sha256') == sha(manifest_raw)
                and manifest.get('project') == project and manifest.get('release_id') == release_id
                and len(rows) == 1 and rows[0].get('sha256') == sha(sealed) and sealed == raw)
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def inspect(root: Path, source: Path = SOURCE) -> dict:
    root, source = plain(root), plain(source)
    manifest = json.loads((root/'manifest.json').read_text(encoding='utf-8-sig'))
    rows = manifest.get('files')
    if not isinstance(rows,list): raise ValueError('Installed manifest has no file list')
    old = {}
    drift = []
    for row in rows:
        name=leaf(row.get('path')); path=plain(root/name)
        if name in old: raise ValueError('Duplicate installed manifest path')
        data=path.read_bytes();old[name]=sha(data)
        if old[name] != row.get('sha256'):
            if not mutable_config(root,name,data): raise ValueError('Installed code/document integrity failed: '+name)
            drift.append(name)
    payload = {p.name:sha(p.read_bytes()) for p in sorted(source.iterdir())
        if p.is_file() and (p.suffix in {'.py','.ps1'} or p.name.endswith('.schema.json'))}
    if not REQUIRED_PAYLOAD <= payload.keys(): raise ValueError('Shared Bridge source is incomplete')
    for name in payload:
        plain(source/name); plain(root/name)
    return {'schema':1,'root':str(root),'source':str(source),'manifest_before_sha256':sha((root/'manifest.json').read_bytes()),
        'existing_files':old,'preserved_config_drift':sorted(drift),'source_files':payload,
        'changed_files':[name for name,digest in payload.items() if old.get(name)!=digest],
        'runtime_touched':False,'credentials_touched':False}


def atomic_bytes(path: Path, data: bytes) -> None:
    fd, name=tempfile.mkstemp(prefix='.bridge-stage-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as handle:
            handle.write(data);handle.flush();os.fsync(handle.fileno())
        os.replace(name,path)
    finally:
        Path(name).unlink(missing_ok=True)


def deploy(root: Path, backup: Path, *, source: Path = SOURCE, accept_config_drift: bool = False) -> dict:
    plan=inspect(root,source)
    if plan['preserved_config_drift'] and not accept_config_drift:
        raise ValueError('Existing mutable config drift requires explicit --accept-existing-config-drift')
    backup=plain(backup)
    if backup.exists() or backup.is_relative_to(root) or backup.is_relative_to(source):
        raise ValueError('Backup must be a new independent directory')
    before = {name:(root/name).read_bytes() if (root/name).exists() else None
        for name in {*plan['existing_files'],*plan['source_files'],'manifest.json'}}
    payload = {name:(source/name).read_bytes() for name in plan['source_files']}
    if any(sha(data)!=plan['source_files'][name] for name,data in payload.items()):
        raise ValueError('Source changed during planning')
    backup.mkdir(parents=True)
    for name,data in before.items():
        if data is not None: (backup/name).write_bytes(data)
    (backup/'deployment-plan.json').write_text(json.dumps(plan,indent=2),encoding='utf-8')
    # Refuse a concurrent configuration/code mutation before the first write.
    for name,data in before.items():
        current=(root/name).read_bytes() if (root/name).exists() else None
        if current!=data: raise ValueError('Installed file changed during backup: '+name)
    written=[]
    try:
        for name,data in payload.items():
            if before[name]!=data:
                atomic_bytes(root/name,data);written.append(name)
        previous=json.loads(before['manifest.json'].decode('utf-8-sig'))
        names=sorted(set(plan['existing_files'])|set(payload))
        updated={**previous,'version':'1.6.0-native-continuity','updated_at':datetime.now(timezone.utc).isoformat(),
            'files':[{'path':name,'sha256':sha((root/name).read_bytes())} for name in names]}
        atomic_bytes(root/'manifest.json',(json.dumps(updated,indent=2,ensure_ascii=False)+'\n').encode('utf-8'))
        written.append('manifest.json')
        verified=inspect(root,source)
        if verified['preserved_config_drift'] or verified['changed_files']:
            raise ValueError('Post-deploy integrity check failed')
        for name in before.keys():
            if before[name] is None or not mutable_config(root,name,before[name]):
                continue
            if (root/name).read_bytes()!=before[name]: raise ValueError('A configuration changed during publication')
        receipt={**plan,'applied':True,'backup':str(backup),'written_files':written,
            'manifest_after_sha256':verified['manifest_before_sha256'],'verified':True}
        (backup/'deployment-receipt.json').write_text(json.dumps(receipt,indent=2),encoding='utf-8')
        return receipt
    except BaseException:
        for name in reversed(written):
            if before[name] is None: (root/name).unlink(missing_ok=True)
            else: atomic_bytes(root/name,before[name])
        raise


def main() -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path(r'C:\AI-Control\web-chat-bridge'))
    parser.add_argument('--backup',type=Path)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--accept-existing-config-drift',action='store_true')
    args=parser.parse_args()
    if args.apply and args.backup is None: parser.error('--apply requires --backup')
    result=deploy(args.root,args.backup,accept_config_drift=args.accept_existing_config_drift) if args.apply else inspect(args.root)
    print(json.dumps(result,indent=2,ensure_ascii=False))
    return 0


if __name__=='__main__': raise SystemExit(main())
