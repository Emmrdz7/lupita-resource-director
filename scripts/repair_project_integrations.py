"""Install repaired project runtimes with backups and context-preserving bindings.

This local maintenance command never terminates a session, reads credentials,
submits model requests or changes project documents. Active sessions must be
closed at a safe point before apply. Historical uncertain work is not replayed.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sys

REPO = Path(__file__).resolve().parents[1]
KIT = REPO / 'templates/project-cli-kit'
sys.path.insert(0, str(KIT))
import upgrade_existing as upgrade
from runtime_templates import WRAPPER
from provision_project import json_text, ps_quote, sha_file
from command_templates import generated_command_skill


def backup(paths: list[Path], destination: Path) -> dict:
    destination.mkdir(parents=True, exist_ok=False)
    rows = []
    for index, path in enumerate(dict.fromkeys(paths)):
        if not path.is_file():
            rows.append({'path': str(path), 'existed': False})
            continue
        data = path.read_bytes()
        target = destination / f'{index:04d}-{path.name}'
        target.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        if sha_file(target) != digest:
            raise RuntimeError('Backup verification failed')
        rows.append({'path': str(path), 'existed': True, 'backup': target.name, 'sha256': digest})
    result = {'schema': 1, 'files': rows, 'created_utc': datetime.now(timezone.utc).isoformat()}
    (destination / 'manifest.json').write_text(json_text(result), encoding='utf-8')
    return result


def wrapper(plan: dict, entry: str) -> str:
    return (WRAPPER.replace('@@RELEASE@@', ps_quote(plan['release_dir']))
            .replace('@@MANIFEST@@', ps_quote(plan['binding']['manifest_sha256']))
            .replace('@@ENTRY@@', ps_quote(entry)))


def python_short_path() -> str:
    import ctypes
    buffer = ctypes.create_unicode_buffer(32768)
    if not ctypes.windll.kernel32.GetShortPathNameW(sys.executable, buffer, len(buffer)):
        raise RuntimeError('Cannot resolve the installed Python command')
    return buffer.value


def integration_changes(plan: dict) -> dict[Path, bytes]:
    project = plan['project']
    control = Path(plan['control_root'])
    scope = control / 'projects' / project
    descriptor = json.loads(plan['descriptor_text'])
    project_root = Path(descriptor['root'])
    release = Path(plan['release_dir'])
    changes = {}
    def put(path, text):
        changes[Path(path)] = text.encode('utf-8')
    registry_path = control / 'project-cli-template/project-registry.json'
    registry = upgrade.read_json(registry_path) if registry_path.is_file() else {'schema': 1, 'projects': {}}
    if registry.get('schema') != 1 or not isinstance(registry.get('projects'), dict):
        raise RuntimeError('Invalid project footer registry')
    registry['projects'][project] = {
        **registry['projects'].get(project, {}), 'root': descriptor['root'],
        'descriptor': str(scope / 'project-descriptor.json'),
        'descriptor_sha256': hashlib.sha256(plan['descriptor_text'].encode('utf-8')).hexdigest(),
        'release_dir': str(release), 'manifest_sha256': plan['binding']['manifest_sha256'],
        'memory_namespace': descriptor['integration_contract']['memory_namespace'],
    }
    put(registry_path, json_text(registry))
    put(control / 'project-cli-template/statusline_dispatcher.py',
        (KIT / 'statusline_dispatcher.py').read_text(encoding='utf-8'))
    work_name = 'work-rpm.ps1' if project == 'rpminc' else 'work-' + project + '.ps1'
    put(scope / work_name, wrapper(plan, 'project_entry.py'))
    put(scope / 'Start-Current-AI.ps1', wrapper(plan, 'project_launcher.py'))
    # Keep desktop shortcut paths stable; each now starts the newly sealed code.
    launch_paths = {
        'rpminc': control / 'chat/Start-RPMINC-AI.ps1',
        'personal': scope / 'chat/Start-Personal-AI.ps1',
        'station': scope / 'chat/Start-Station-AI.ps1',
        'tcna': scope / 'Start-tcna-AI.ps1',
    }
    launch_text = """#Requires -Version 5.1
[CmdletBinding()]
param([string]$Conversation = '')
$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = @@TITLE@@
Set-Location -LiteralPath @@WORKSPACE@@
$parameters = @()
if ($Conversation) { $parameters += @('--conversation', $Conversation) }
& @@START@@ @parameters
exit $LASTEXITCODE
""".replace('@@TITLE@@', ps_quote(descriptor['name'])).replace('@@WORKSPACE@@', ps_quote(descriptor['root'])).replace('@@START@@', ps_quote(scope / 'Start-Current-AI.ps1'))
    put(launch_paths.get(project, scope / ('Start-' + project + '-AI.ps1')), launch_text)
    jev_path = scope / 'config/jev.json'
    old_jev = upgrade.read_json(jev_path if jev_path.is_file() else control / 'config/jev.json')
    old_jev.update(enabled=True, mode='director', director_projects=[project],
                   request_total_timeout_seconds=10.0, automatic_promotion=False)
    put(jev_path, json_text(old_jev))
    frontdoor_path = scope / 'config/frontdoor.json'
    frontdoor = upgrade.read_json(frontdoor_path)
    # Preserve generation/activation time so past or uncertain turns cannot replay.
    frontdoor.update(native_hook_path=str(release / 'project_director_hook.py'))
    put(frontdoor_path, json_text(frontdoor))
    hooks_path = project_root / '.agents/hooks.json'
    hooks = upgrade.read_json(hooks_path) if hooks_path.is_file() else {}
    command = (python_short_path() + ' -B ' + str(release / 'project_director_hook.py')
               + ' --descriptor ' + str(scope / 'project-descriptor.json') + ' --event ')
    if any(char in str(release) + str(scope) for char in ' \"'):
        raise RuntimeError('Native hook requires a validated space-free controller path')
    def event(name):
        current = command.replace('project_director_hook.py', 'native_command_hook.py') if name == 'pre-invocation' else command
        return {'type': 'command', 'command': current + name, 'timeout': 4}
    hooks['project-director-continuity'] = {
        'PreInvocation': [event('pre-invocation')],
        'PostToolUse': [{'matcher': '*', 'hooks': [event('post-tool')]}],
        'Stop': [event('stop')],
    }
    put(hooks_path, json_text(hooks))
    put(project_root / '.agents/skills/command/SKILL.md', generated_command_skill(project, scope / work_name))
    put(project_root / '.agents/rules/resource-director.md',
        '# Resource director and memory\n\n'
        f'This project is {project}; use its private controller {scope / work_name}. '
        'Jev selects the worker for substantial tasks; programmatic ranking stays SHADOW. '
        'Follow the fixed native host dispatch once; never create a second delegate for the same request. '
        'Report unavailable resources or failed checks truthfully. Do not silently take over a failed delegate. '
        'Trivial replies and explicitly active live meetings stay in this conversation. '
        f'Use only Obsidian namespace {descriptor["integration_contract"]["memory_namespace"]}. '
        'After meaningful work persist a concise factual checkpoint through the controller MCP path. '
        'Do not paste whole transcripts, secrets, or another project context. '
        'A shadow observation is not proof of independent training or verified task success.\n')
    rule_path = project_root / '.agents/rules/resource-director.md'
    changes[rule_path] += (
        '\n## Bridge advisory resources\n\n'
        'Jev chooses ChatGPT Personal, DeepSeek or no advisor within the managed task route. '
        'Use ChatGPT Personal for substantial nonurgent research, architecture, planning, evidence comparison and synthesis. '
        'Use DeepSeek for independent technical reasoning, algorithms, mathematics and alternative debugging hypotheses. '
        'Simple changes, live meetings and urgent operations stay on the fast path. '
        'Send only the bounded redacted context of this project under its configured standing policy. '
        'Enterprise accounts and GitLab remain retired. Do not route to bypass a refusal, permissions or account limits. '
        'Do not manually start a second advisor for an already managed request. '
        'A pending durable research job is pending, not completed: preserve its UUID and use this controller\'s '
        'bridge-research get/collect command to retrieve the same report. Never resend after an uncertain result. '
        'The assistant manages collection; the user should not prepare packets or run these commands. '
        'Archive the complete verified delivery in the owning project, review it locally and store only a concise '
        'evidence-linked memory checkpoint through Obsidian MCP. Report actual web mode and sources observed; '
        'do not claim Pro, deep research, web quota or successful implementation without evidence.\n'
        'Choose only the advisor/mode pairs offered by this project\'s current Bridge catalog. '
        'An enabled adapter is eligibility, not proof of a selected mode: ChatGPT Pro requires its actual power '
        'selector evidence, and deep-research requires its actual research tool evidence before send. '
        'If the page is Work, report Work; never infer Pro mode from a subscription or silently downgrade an explicit mode request. '
        'DeepSeek remains chat advice with separately verified DeepThink when configured. '
        'After a browser/service restart, reconnect only through the enrolled own-profile marker, original profile evidence '
        'and the dedicated saved route; verify the account and actual new session. If that proof fails, stop and report '
        'the specific missing identity evidence. Never adopt another tab by origin, trust stale page IDs, resend an '
        'uncertain request, or overwrite historical receipts.\n'
    ).encode('utf-8')
    return changes


def apply(project: str, control: Path, evidence: Path) -> dict:
    plan = upgrade.make_upgrade_plan(project, control, kit_dir=KIT)
    changes = integration_changes(plan)
    backup_path = evidence / (project + '-before')
    paths = [Path(plan[key]) for key in ('binding_path', 'descriptor_path', 'policy_path')]
    saved = backup(paths + list(changes), backup_path)
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / (project + '-plan.json')).write_text(json_text(plan), encoding='utf-8')
    receipt = upgrade.apply_upgrade(plan, session_stopped=True)
    try:
        for path, data in changes.items():
            upgrade._atomic_text(path, data.decode('utf-8'))
        # Every published descriptor and private release must agree byte-for-byte.
        if Path(plan['descriptor_path']).read_bytes() != (Path(plan['release_dir']) / 'project-descriptor.json').read_bytes():
            raise RuntimeError('Descriptor publication mismatch')
    except Exception:
        upgrade.rollback_upgrade(plan, receipt, session_stopped=True)
        for row in saved['files']:
            path = Path(row['path'])
            if row['existed']:
                upgrade._atomic_text(path, (backup_path / row['backup']).read_bytes().decode('utf-8'))
            elif path.is_file():
                path.unlink()
        raise
    receipt.update(integration_files=[{'path': str(path), 'sha256': sha_file(path)} for path in changes],
                   backup=str(backup_path), previous_context_preserved=True)
    (evidence / (project + '-receipt.json')).write_text(json_text(receipt), encoding='utf-8')
    return {'project': project, 'release_dir': plan['release_dir'], 'backup': str(backup_path),
            'status': receipt['status'], 'context_changed': False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True, help='Existing sealed project ID')
    parser.add_argument('--control-root', type=Path, default=Path(r'C:\AI-Control'))
    parser.add_argument('--evidence', type=Path, required=True)
    args = parser.parse_args()
    print(json_text(apply(args.project, args.control_root, args.evidence)))
