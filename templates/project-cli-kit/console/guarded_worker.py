"""One preselected Codex task with controller-owned tools and no rerouting.

The outer launcher owns the operation receipt, metrics and final result. This
adapter owns only the app-server turn and an isolated, resumable evidence file.
It never retries a request or runs a second director.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import sys
import uuid

HOST_FILES = ('guarded_worker.py', 'guarded_tools.py','guarded_media.py', 'guarded_command.py', 'codex_conversation.py', 'agy_conversation.py',
              'project_agent.py', 'project_console.py', 'console_session.py', 'console_input.py')


def acquire_lease(path):
    """OS-released lease; a crash releases the lock, never the operation hold."""
    handle = Path(path).open('a+b')
    try:
        if handle.seek(0, 2) == 0:
            handle.write(b'0'); handle.flush()
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except BaseException:
        handle.close()
        raise


def _inside(path, root):
    return path == root or root in path.parents


def load_job(path, digest):
    path = Path(path).resolve()
    if not re.fullmatch(r'[a-f0-9]{64}', digest) or path.stat().st_size > 131072:
        raise ValueError('Invalid controlled worker descriptor')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('Controlled worker descriptor changed')
    job = json.loads(raw)
    if job.get('schema') != 1 or job.get('selected', {}).get('agent') not in {'codex', 'agy'}:
        raise ValueError('Controlled worker requires an already selected controlled route')
    for key in ('project', 'packet_id', 'request_id', 'workflow_id'):
        if not isinstance(job.get(key), str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}', job[key]):
            raise ValueError('Invalid task identity')
    for key in ('source_root', 'host_root', 'project_root', 'config_root', 'control_root', 'result_dir', 'final_output'):
        value = Path(job[key])
        if not value.is_absolute() or value.is_symlink():
            raise ValueError('Invalid controlled worker path')
        job[key] = str(value.resolve())
    expected = Path(job['config_root']) / 'results' / job['project'] / job['packet_id']
    if (Path(job['result_dir']) != expected or path.parent != expected
            or Path(job['final_output']) != expected / 'final.txt'):
        raise ValueError('Controlled worker result ownership mismatch')
    if job['sandbox_policy'].get('type') not in {'readOnly', 'workspaceWrite'}:
        raise ValueError('Unsupported worker sandbox policy')
    if job['sandbox_policy'].get('type') == 'workspaceWrite':
        if job['sandbox_policy'].get('writableRoots') != [job['project_root']]:
            raise ValueError('Worker writable roots do not match its project')
    return job


def seal_runtime(job):
    """Immutable execution code outside the writable engineering workspace.

    Master may edit its source while working. Tool enforcement therefore loads
    this verified snapshot, never code that the same worker just modified.
    """
    source, host = Path(job['source_root']), Path(job['host_root'])
    files = {}
    for path in (source / 'work_control').rglob('*.py'):
        if path.is_symlink() or not _inside(path.resolve(), source):
            raise ValueError('Unsafe runtime source')
        files['src/' + path.relative_to(source).as_posix()] = path.read_bytes()
    for name in HOST_FILES:
        path = host / name
        if not path.is_file() or path.is_symlink() or not _inside(path.resolve(), host):
            raise ValueError('Controlled worker host incomplete')
        files['host/' + name] = path.read_bytes()
    if not files or 'src/work_control/execution_guard.py' not in files:
        raise ValueError('Controlled runtime is incomplete')
    hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in sorted(files.items())}
    digest = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    snapshot = Path(job['control_root']) / 'projects' / job['project'] / 'releases' / ('guarded-runtime-' + digest[:20])
    if _inside(snapshot.resolve(), Path(job['project_root'])):
        raise ValueError('Controlled runtime must remain outside the worker workspace')
    for name, raw in files.items():
        path = snapshot / name
        if path.is_symlink() or not _inside(path.resolve(), snapshot.resolve()):
            raise ValueError('Unsafe sealed runtime destination')
        if path.exists():
            if path.read_bytes() != raw:
                raise ValueError('Sealed runtime was modified; refusing replacement')
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('xb') as handle:
            handle.write(raw)
    return snapshot, hashes


def bind_runtime(job):
    snapshot, hashes = seal_runtime(job)
    os.environ.update(AI_CONTROL_ROOT=job['config_root'], AI_CONTROL_GUARD_ROOT=job['control_root'],
                      AI_CONTROL_WORKFLOW_ID=job['workflow_id'], PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
    sys.path[:0] = [str(snapshot / 'host'), str(snapshot / 'src')]
    importlib.invalidate_caches()
    return snapshot, hashes


def execute(job, prompt, *, client_factory=None):
    snapshot, hashes = bind_runtime(job)
    from codex_conversation import Client, Conversation, ApprovalRequired
    from project_agent import server_command
    from guarded_tools import atomic_context
    from work_control import codex_accounts, execution_guard
    from work_control.guarded_launch import native_runtime

    selected = job['selected']
    is_agy = selected['agent'] == 'agy'
    if is_agy:
        from work_control.agy_controlled import require_adapter_ready
        accepted = require_adapter_ready(selected, root=job['control_root'])
        from agy_conversation import Client as AgyClient, Conversation as AgyConversation, owned_command
    # Codex's native command service is a local executor, not a second model.
    # AGY reasoning is charged only to AGY; no Codex inference is requested.
    account = codex_accounts.get_account('personal' if is_agy else str(selected.get('account_pool_id') or ''))
    identity = codex_accounts.read_identity(account)
    if not is_agy and (selected.get('pool') != account['pool'] or selected.get('account_binding_id') != identity['account_id']
            or selected.get('account_binding_email') != identity.get('account_email', identity.get('email'))):
        raise ValueError('Selected account identity changed; no provider task was sent')
    root = Path(job['control_root'])
    folder = root / 'projects' / job['project'] / 'runtime/recovery-console'
    folder.mkdir(parents=True, exist_ok=True)
    lock = folder / 'guarded-worker.lock'
    lease = acquire_lease(lock)
    context_path = folder / 'guard-context.json'
    client = None
    usage = {}
    operation = 'worker-turn-' + hashlib.sha256(job['packet_id'].encode()).hexdigest()
    claimed = False
    turn_attempted = False
    terminal = 'uncertain'

    def check_dispatch():
        execution_guard.require_dispatch(job['project'], job['workflow_id'], selected=selected, root=root)

    def no_approval(event):
        check_dispatch()
        raise ApprovalRequired('Headless worker requires user approval; stopped without accepting: ' + str(event.get('method', 'unknown')))

    def event_received(event):
        check_dispatch()
        payload = event.get('params') or {}
        if event.get('method') == 'thread/tokenUsage/updated':
            tokens = payload.get('tokenUsage') or {}
            measured = tokens.get('total') or tokens.get('last') or {}
            for native, key in (('inputTokens', 'input_tokens'), ('outputTokens', 'output_tokens'),
                                ('totalTokens', 'total_tokens'), ('cachedInputTokens', 'cached_input_tokens')):
                if type(measured.get(native)) is int and measured[native] >= 0:
                    usage[key] = measured[native]
        # Keep progress machine-readable without logging credentials or prompts.
        if event.get('method') in {'item/started', 'item/completed'}:
            item = payload.get('item') or {}
            print(json.dumps({'type': event['method'].replace('/', '.'), 'item': {
                'id': item.get('id'), 'type': item.get('type'), 'status': item.get('status')}}), flush=True)

    try:
        check_dispatch()
        execution_guard.claim_operation(job['project'], job['workflow_id'], operation, selected=selected, root=root)
        claimed = True
        runtime = native_runtime()
        context = {'schema': 1, 'active': True, 'project': job['project'], 'control_root': str(root),
                   'project_root': job['project_root'], 'selected': selected, 'account_home': str(account['home']),
                   'native_runtime': runtime, 'workflow_id': job['workflow_id'], 'request_id': job['request_id'],
                   'mode': job['mode'], 'sandbox_policy': job['sandbox_policy']}
        if job['project'] == 'lupita':
            manifest = {'schema': 1, 'project': 'lupita', 'source_root': str(snapshot / 'src'),
                        'config_root': job['config_root'], 'project_root': job['project_root'],
                        'files': {name[4:]: digest for name, digest in hashes.items() if name.startswith('src/')}}
            manifest_path = root / 'projects/lupita/guarded-runtime-binding.json'
            atomic_context(manifest_path, manifest)
            context.update(binding_manifest=str(manifest_path),
                           binding_sha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest())
        atomic_context(context_path, context)
        env = codex_accounts.account_environment(account)
        env.update(PYTHONUTF8='1', PYTHONIOENCODING='utf-8', AI_CONTROL_GUARD_ROOT=str(root))
        if is_agy:
            command = owned_command(accepted['runtime_path'], Path(job['result_dir']) / 'agy-isolation',
                                    context_path, Path(job['result_dir']) / 'guarded-transport')
        else:
            command = server_command(runtime, account['home'], context_path)
            command += ['-c', 'cli_auth_credentials_store="file"', '-c', 'forced_login_method="chatgpt"']
        client = (client_factory or (AgyClient if is_agy else Client))(command,
                    job['project_root'], env, Path(job['result_dir']) / 'guarded-transport')
        client.start()
        if not is_agy:
            checked = codex_accounts.validate_snapshot(account, {
                'account': client.request('account/read', {}), 'rate_limits': client.request('account/rateLimits/read', {})})
            if checked['account_id'] != identity['account_id']:
                raise ValueError('Provider account identity differs from the selected pool')
        binding = ({'provider': 'agy', 'email': accepted['account_email'], 'control_root': str(root)} if is_agy else {
                    'account_id': identity['account_id'], 'pool': selected['pool'], 'user_id': identity['user_id']})
        conversation = (AgyConversation if is_agy else Conversation)(client, job['project'], job['project_root'],
            Path(job['result_dir']) / ('guarded-agy-thread.json' if is_agy else 'guarded-thread.json'), account_binding=binding)
        instructions = ('You are the worker already selected by Jev. Execute the supplied task; do not reroute, '
            'launch another AI worker, or repeat uncertain operations. Use only lupita_guarded.run_command '
            'for local commands and file operations. The reasoning turn has no native execution environment. '
            'Respect task permissions and project scope. Tool failure stops dependent actions; report the '
            'evidence without claiming completion. Do not start a background process or a polling loop. '
            'The supplied packet contains the complete task, context and required output/handoff contract.')
        parameters = {'cwd': job['project_root'], 'model': selected['model'], 'sandbox': 'workspace-write',
                      'approvalPolicy': 'on-request', 'approvalsReviewer': 'user',
                      'developerInstructions': instructions, 'environments': []}
        check_dispatch()
        conversation.ensure_thread({**parameters, 'ephemeral': True},
                                   {key: value for key, value in parameters.items() if key != 'environments'})
        turn_attempted = True
        outcome = conversation.turn({'cwd': job['project_root'], 'model': selected['model'],
            'effort': selected.get('effort'), 'input': [{'type': 'text', 'text': prompt}],
            'approvalPolicy': 'on-request', 'sandboxPolicy': job['sandbox_policy'], 'environments': [],
            'summary': 'concise', 'clientUserMessageId': str(uuid.uuid4())},
            eventcallback=event_received, approvalcallback=no_approval, dispatch_guard=check_dispatch,
            timeout=job['timeout_seconds'])
        if is_agy:
            for key, value in (outcome.get('usage') or {}).items():
                if type(value) is int and value >= 0:
                    usage[key] = value
        check_dispatch()
        terminal = 'response_received_unverified' if outcome['status'] == 'completed' else 'failed'
        Path(job['final_output']).write_text(outcome.get('final_text', ''), encoding='utf-8')
        print(json.dumps({'type': 'turn.completed', 'usage': usage, 'status': outcome['status']}) , flush=True)
        return 0 if outcome['status'] == 'completed' else 130 if outcome['status'] == 'interrupted' else 2
    except BaseException as error:
        if is_agy:
            from work_control.provider_health import observe_acp_failure
            observe_acp_failure(selected, error, job['packet_id'], root=root)
        raise
    finally:
        # Never erase the operation/result or transcript. Only revoke this
        # controller's active tool capability after the turn ends.
        try:
            if claimed:
                state = terminal if turn_attempted else 'failed'
                execution_guard.finish_operation(job['project'], job['workflow_id'], operation, state=state,
                    reason='' if state == 'response_received_unverified' else 'worker_turn_incomplete', root=root)
        finally:
            try:
                atomic_context(context_path, {'schema': 1, 'project': job['project'], 'active': False})
            finally:
                try:
                    if client:
                        client.close()
                finally:
                    lease.close()


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--job', required=True)
    parser.add_argument('--sha256', required=True)
    args = parser.parse_args(argv)
    try:
        job = load_job(args.job, args.sha256)
        prompt = sys.stdin.read()
        if not prompt.strip():
            raise ValueError('Empty worker packet')
        return execute(job, prompt)
    except BaseException as error:
        print('Controlled worker stopped: ' + type(error).__name__ + ': ' + str(error)[:1200], file=sys.stderr, flush=True)
        return 130 if isinstance(error, KeyboardInterrupt) else 2


if __name__ == '__main__':
    raise SystemExit(main())
