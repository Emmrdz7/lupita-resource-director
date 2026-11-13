"""Existing Chrome profile controller for one project's dedicated work tab.

The work transport is separate from the two advisory origins. A fresh local
anchor is opened by Chrome's explicit --profile-directory switch. A unique MCP
match enrolls only that tab; no other tab is adopted by its domain or numeric ID.
The registration records actual launch evidence, never a fabricated CUA proof.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit, parse_qsl
import uuid

from devtools_service import DevtoolsService, RemoteMCP, _plain, _write_state
from devtools_transport import StdioMCP, ProfileEnrollment, TransportError, observed_page_urls

WORK_TOOLS = {'list_pages', 'take_snapshot', 'navigate_page', 'click', 'fill', 'press_key'}
SECRET_FIELD = re.compile(r'password|passcode|one.time|verification code|contrase[nñ]a|authenticator|cvv|api.?key|recovery code', re.I)
COMMUNICATION = re.compile(r'\b(send|enviar|publish|publicar|post|tweet|share|compartir)\b', re.I)
SECRET_QUERY = re.compile(r'(^|_)(code|token|secret|password|assertion|ticket)($|_)', re.I)


def stamp():
    return datetime.now(timezone.utc).isoformat()


def process_alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0); return True
    except OSError:
        return False


@contextmanager
def startup_lock(path):
    with path.open('a+b') as handle:
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise TransportError('Another caller is starting this project browser') from exc
        yield


def body(receipt):
    return '\n'.join(b['text'] for b in receipt.result.get('content', []) if b.get('type') == 'text')


def safe_url(value, *, restore=False):
    parsed = urlsplit(value)
    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password
            or len(value) > 3000 or any(ord(c) < 32 for c in value)):
        raise TransportError('Only explicit HTTP(S) destinations without embedded credentials are accepted')
    if restore and (any(SECRET_QUERY.search(k) for k, _ in parse_qsl(parsed.query + '&' + parsed.fragment))
                    or parsed.hostname in {'login.microsoftonline.com', 'accounts.google.com', 'auth.openai.com'}):
        raise TransportError('Authentication callback URLs are not automatically restored')
    return value


def load_config(path):
    path = _plain(path)
    c = json.loads(path.read_text(encoding='utf-8-sig'))
    if (c.get('schema') != 1 or c.get('enabled') is not True or c.get('transport') != 'chrome-devtools-project'
            or not re.fullmatch(r'[a-z][a-z0-9-]{0,47}', c.get('project', ''))
            or c.get('user_authorized') is not True or not c.get('authorization')):
        raise TransportError('An explicitly authorized project/profile configuration is required')
    scope = _plain(c['scope'])
    if path.parent != scope / 'config' or scope.name != c['project']:
        raise TransportError('Project configuration is outside its registered scope')
    directory = c.get('profile_directory', '')
    if not re.fullmatch(r'Default|Profile [0-9]+', directory):
        raise TransportError('An existing Chrome profile directory is required')
    userdata = _plain(c['chrome_user_data'])
    if os.name == 'nt' and userdata != Path(os.environ['LOCALAPPDATA']) / 'Google/Chrome/User Data':
        raise TransportError('This controller supports only the verified existing default Chrome data root')
    profiles = json.loads((userdata / 'Local State').read_text(encoding='utf-8'))['profile']['info_cache']
    if (profiles.get(directory, {}).get('name') != c.get('profile_name')
            or not (userdata / directory / 'Preferences').is_file()):
        raise TransportError('The registered Chrome profile is missing or has changed; no fallback')
    chrome = _plain(c['chrome_executable'])
    if chrome.name.lower() != 'chrome.exe' or not chrome.is_file():
        raise TransportError('The registered Chrome executable is unavailable')
    return c, scope


class WorkMCP(StdioMCP):
    def __init__(self, *args, anchor_url, work_state, **kwargs):
        super().__init__(*args, **kwargs)
        self.anchor_url = anchor_url
        self.work_state = work_state
        self.work_page = None

    def list_tools(self, *, timeout=15):
        receipt = self._rpc('tools/list', {}, timeout)
        rows = receipt.result.get('tools', [])
        self._tools = {r['name']: r for r in rows if r.get('name') in WORK_TOOLS}
        if set(self._tools) != WORK_TOOLS:
            raise TransportError('Required official browser tools are unavailable')
        return list(self._tools.values()), receipt

    def authorize_page(self, page_id, inventory):
        if (inventory is not self._last_inventory or inventory.session_id != self.session_id
                or time.monotonic() - self._inventory_at > 60):
            raise TransportError('A fresh own browser inventory is required')
        urls = observed_page_urls(body(inventory), page_id)
        if len(urls) != 1:
            raise TransportError('Work tab is missing or ambiguous')
        if self.work_page is None:
            all_matches = [int(i) for i in re.findall(r'^([0-9]+): ', body(inventory), re.M)
                           if observed_page_urls(body(inventory), int(i)) == [self.anchor_url]]
            if urls != [self.anchor_url] or all_matches != [page_id]:
                raise TransportError('Work tab does not match the fresh profile-launch anchor')
            self.work_page = page_id
        if page_id != self.work_page:
            raise TransportError('Other browser tabs are outside this project session')
        safe_url(urls[0])
        if page_id in self._page_grants and self._page_grants[page_id] != urls[0]:
            self._snapshots.pop(page_id, None)
        self._page_grants[page_id] = urls[0]
        self._authorized_once.add(page_id)
        return urls[0]

    def call_tool(self, name, arguments, *, timeout=20):
        if not self._initialized or name not in self._tools or name not in WORK_TOOLS:
            raise TransportError('Unsupported project browser capability')
        permitted = {
            'list_pages': set(), 'take_snapshot': {'pageId', 'verbose'},
            'navigate_page': {'pageId', 'type', 'url'}, 'click': {'pageId', 'uid'},
            'fill': {'pageId', 'uid', 'value'}, 'press_key': {'pageId', 'key'},
        }[name]
        if not isinstance(arguments, dict) or set(arguments) - permitted:
            raise TransportError('Unexpected browser arguments')
        pid = arguments.get('pageId')
        if name != 'list_pages':
            self.authorize_page(pid, self._last_inventory)
        if name == 'navigate_page':
            if arguments.get('type') not in {'url', 'back', 'forward', 'reload'}:
                raise TransportError('Unsupported navigation')
            if arguments['type'] == 'url':
                safe_url(arguments.get('url', ''))
            arguments = {**arguments, 'handleBeforeUnload': 'dismiss'}
        if name in {'click', 'fill', 'press_key'}:
            snap, when = self._snapshots.get(pid, (None, 0))
            if snap is None or time.monotonic() - when > 120:
                raise TransportError('Read a current work-page snapshot before interacting')
            if name in {'click', 'fill'}:
                uid = arguments.get('uid', '')
                if not re.fullmatch(r'[0-9]+_[0-9]+', uid):
                    raise TransportError('An observed element UID is required')
                lines = re.findall(r'^\s*uid=' + re.escape(uid) + r' .*$', body(snap), re.M)
                if len(lines) != 1:
                    raise TransportError('Element is not in the current work-page snapshot')
                if SECRET_FIELD.search(lines[0]):
                    raise TransportError('Complete authentication or confidential credential entry yourself')
                if name == 'click' and COMMUNICATION.search(lines[0]):
                    raise TransportError('Sending or sharing communications remains manual')
                if name == 'fill' and (not isinstance(arguments.get('value'), str)
                                      or len(arguments['value']) > 16000 or '\x00' in arguments['value']):
                    raise TransportError('Invalid bounded field value')
            if name == 'press_key' and arguments.get('key') not in {
                    'Escape', 'Tab', 'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End', 'PageUp', 'PageDown'}:
                raise TransportError('Blind submission keys are disabled; use an observed control')
        receipt = self._rpc('tools/call', {'name': name, 'arguments': arguments}, min(timeout, 60))
        if receipt.result.get('isError'):
            raise TransportError('Browser action failed; do not automatically repeat a mutation')
        if name == 'list_pages':
            self._last_inventory, self._inventory_at = receipt, time.monotonic()
        elif name == 'take_snapshot':
            self._snapshots[pid] = (receipt, time.monotonic())
            url = self._page_grants[pid]
            try:
                safe_url(url, restore=True)
                if url != self.anchor_url:
                    _write_state(self.work_state, {'schema': 1, 'last_url': url, 'observed_at': stamp(),
                        'profile_name': self.expected_profile, 'session_id': self.session_id})
            except TransportError:
                pass
        else:
            self._snapshots.pop(pid, None)
        return receipt


class WorkService(DevtoolsService):
    def _status(self):
        return {**super()._status(), 'profile_name': self.client.expected_profile, 'purpose': 'project_work'}

    def _health(self):
        self._last_health_at = time.monotonic()
        _write_state(self.state_path.parent / 'work-browser-health.json', {
            'schema': 1, 'observed_at': stamp(), 'profile_name': self.client.expected_profile,
            'status': 'ready' if self.client.process.poll() is None and self.client.work_page is not None else 'unavailable',
            'session_id': self.client.session_id, 'page_id': self.client.work_page,
            'evidence_source': 'explicit_chrome_profile_launch_and_unique_local_anchor',
            'account_verified': False})


def serve(config_path):
    config, scope = load_config(config_path)
    runtime = scope / 'runtime' / 'work-browser'
    runtime.mkdir(parents=True, exist_ok=True)
    nonce = uuid.uuid4().hex
    class Anchor(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != '/lupita/' + nonce:
                self.send_error(404); return
            page = ('<!doctype html><title>LupItA ' + config['project'] + '</title><h1>LupItA — '
                    + config['profile_name'] + '</h1><p>Conexión de navegador del proyecto.</p>').encode('utf-8')
            self.send_response(200); self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(page))); self.send_header('Cache-Control', 'no-store')
            self.end_headers(); self.wfile.write(page)
        def log_message(self, *args):
            pass
    anchor = ThreadingHTTPServer(('127.0.0.1', 0), Anchor)
    threading.Thread(target=anchor.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{anchor.server_port}/lupita/{nonce}'
    proof = {'schema': 1, 'observed_at': stamp(), 'project': config['project'],
             'profile_name': config['profile_name'], 'profile_directory': config['profile_directory'],
             'evidence_source': 'verified_existing_chrome_profile_launch', 'anchor_url': url,
             'authorization': config['authorization'], 'original_binding_sha256': config['original_binding_sha256']}
    digest = hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()
    _write_state(runtime / ('registration-' + nonce + '.json'), proof)
    enrollment = ProfileEnrollment(config['profile_name'], config['authorization'], digest,
                                  proof['observed_at'], True, (url,))
    flags = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
    subprocess.Popen([config['chrome_executable'], '--profile-directory=' + config['profile_directory'], url],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags)
    c = WorkMCP(config['argv'], cwd=config['cwd'], expected_profile=config['profile_name'], enrollment=enrollment,
                expected_version=config.get('expected_version', '1.12.0'), anchor_url=url,
                work_state=runtime / 'work-state.json')
    try:
        print(json.dumps({'stage': 'initialize', 'at': stamp()}), flush=True)
        c.initialize()
        print(json.dumps({'stage': 'tools', 'at': stamp()}), flush=True)
        c.list_tools()
        for _ in range(15):
            print(json.dumps({'stage': 'discover_profile_anchor', 'at': stamp()}), flush=True)
            inv = c.call_tool('list_pages', {}, timeout=60)
            ids = [int(i) for i in re.findall(r'^([0-9]+): ', body(inv), re.M)
                   if observed_page_urls(body(inv), int(i)) == [url]]
            if len(ids) == 1:
                c.authorize_page(ids[0], inv); break
            if len(ids) > 1:
                raise TransportError('Duplicated profile anchor; no browser session adopted')
            time.sleep(.4)
        else:
            raise TransportError('Chrome did not open the registered profile anchor; check Chrome approval or profile lock')
        restore = runtime / 'work-state.json'
        if restore.exists():
            last = json.loads(restore.read_text(encoding='utf-8'))
            if last.get('profile_name') == config['profile_name']:
                try:
                    destination = safe_url(last.get('last_url', ''), restore=True)
                    c.call_tool('navigate_page', {'pageId': c.work_page, 'type': 'url', 'url': destination})
                except TransportError:
                    pass
        print(json.dumps({'stage': 'ready', 'at': stamp(), 'page_id': c.work_page}), flush=True)
        WorkService(c, runtime / 'service.json').serve_forever()
    finally:
        c.close(); anchor.shutdown(); anchor.server_close()


def connect(config_path, *, start=True):
    config, scope = load_config(config_path)
    runtime = scope / 'runtime' / 'work-browser'; runtime.mkdir(parents=True, exist_ok=True)
    with startup_lock(runtime / 'startup.lock'):
        return _connect_locked(config_path, config, runtime, start=start)


def _connect_locked(config_path, config, runtime, *, start):
    path = runtime / 'service.json'
    try:
        client = RemoteMCP(path)
        result = client.status()
        if result.get('running') and result.get('profile_name') == config['profile_name'] and result.get('purpose') == 'project_work':
            return client, config, runtime
    except (OSError, ValueError, TransportError):
        pass
    if not start:
        raise TransportError('Project browser is not running')
    # Startup ownership is separate from broker jobs and never changes them.
    owner = runtime / 'launch.json'
    if owner.exists():
        old = json.loads(owner.read_text(encoding='utf-8'))
        if process_alive(old.get('pid')):
            raise TransportError('Project browser is starting or needs its existing connection checked')
    out = open(runtime / 'service.stdout.log', 'ab'); err = open(runtime / 'service.stderr.log', 'ab')
    try:
        p = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()), '--config', str(config_path), '--serve'],
            stdin=subprocess.DEVNULL, stdout=out, stderr=err,
            **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}))
        _write_state(owner, {'pid': p.pid, 'started_at': stamp()})
    finally:
        out.close(); err.close()
    for _ in range(280):
        if p.poll() is not None:
            raise TransportError('Project browser startup failed; see its scoped service.stderr.log')
        try:
            client = RemoteMCP(path)
            observed = client.status()
            if (observed.get('running') and observed.get('profile_name') == config['profile_name']
                    and observed.get('purpose') == 'project_work'):
                return client, config, runtime
        except (OSError, ValueError, TransportError):
            pass
        time.sleep(.25)
    raise TransportError('Project browser is still starting; no browser action was repeated')


def perform(config_path, action, *, target=None, value=None, url=None, max_chars=10000):
    c, config, runtime = connect(config_path, start=action != 'status')
    status = c.status()
    ids = status.get('approved_page_ids', [])
    if len(ids) != 1:
        raise TransportError('Project browser must own exactly one dedicated work tab')
    page = ids[0]
    inv = c.call_tool('list_pages', {})
    current = c.authorize_page(page, inv)
    if action in {'status', 'open', 'tabs'}:
        return {'project': config['project'], 'profile': config['profile_name'], 'page_id': page,
                'url': current, 'status': 'ready', 'scope': 'dedicated_work_tab', 'account_verified': False}
    if action in {'snapshot', 'find'}:
        receipt = c.call_tool('take_snapshot', {'pageId': page, 'verbose': False})
        output = body(receipt)
        if action == 'find':
            output = '\n'.join(line for line in output.splitlines() if (value or '').casefold() in line.casefold())
    else:
        mapping = {'goto': ('navigate_page', {'type': 'url', 'url': url or ''}),
                   'reload': ('navigate_page', {'type': 'reload'}), 'go-back': ('navigate_page', {'type': 'back'}),
                   'go-forward': ('navigate_page', {'type': 'forward'}), 'click': ('click', {'uid': target}),
                   'fill': ('fill', {'uid': target, 'value': value}), 'press': ('press_key', {'key': value})}
        if action not in mapping:
            raise TransportError('Unsupported scoped project-browser action')
        name, arguments = mapping[action]
        action_id = str(uuid.uuid4())
        event_path = runtime / ('action-' + action_id + '.json')
        event = {'schema': 1, 'id': action_id, 'project': config['project'], 'action': action,
                 'accepted_at': stamp(), 'status': 'accepted', 'session_id': c.session_id,
                 'arguments_sha256': hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest()}
        _write_state(event_path, event)
        try:
            action_receipt = c.call_tool(name, {'pageId': page, **arguments})
        except (OSError, ValueError, TransportError) as exc:
            _write_state(event_path, {**event, 'status': 'effect_unknown', 'error': str(exc)[:300]})
            return {'status': 'effect_unknown', 'project': config['project'], 'action_id': action_id,
                    'evidence': str(event_path), 'error': str(exc)[:300], 'automatic_retry': False}
        _write_state(event_path, {**event, 'status': 'action_returned', 'receipt': action_receipt.metadata()})
        try:
            inv = c.call_tool('list_pages', {}); current = c.authorize_page(page, inv)
            receipt = c.call_tool('take_snapshot', {'pageId': page, 'verbose': False})
        except (OSError, ValueError, TransportError) as exc:
            return {'status': 'action_returned_followup_failed', 'project': config['project'], 'action_id': action_id,
                    'evidence': str(event_path), 'action_receipt': action_receipt.metadata(),
                    'error': str(exc)[:300], 'automatic_retry': False}
        output = body(receipt)
    return {'project': config['project'], 'profile': config['profile_name'], 'page_id': page, 'url': current,
            'action': action, 'result': output[:max(200, min(int(max_chars), 30000))], 'actual_chars': len(output),
            'receipt': receipt.metadata()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, required=True); parser.add_argument('--serve', action='store_true')
    parser.add_argument('--action', default='status'); parser.add_argument('--target'); parser.add_argument('--value')
    parser.add_argument('--url'); parser.add_argument('--max-chars', type=int, default=10000)
    args = parser.parse_args()
    if args.serve:
        serve(args.config); return 0
    print(json.dumps(perform(args.config, args.action, target=args.target, value=args.value, url=args.url,
                             max_chars=args.max_chars), ensure_ascii=True))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TransportError) as exc:
        print(json.dumps({'status': 'blocked', 'error': str(exc)[:500]}, ensure_ascii=True)); raise SystemExit(2)
