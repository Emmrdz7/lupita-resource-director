"""Owner-only Tailscale console for the SAME Master process and request queue."""
from __future__ import annotations

import hmac
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .config import save_json
from .master_progress import render, snapshot


_IS_WINDOWS = os.name == 'nt'


HTML = '''<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>LupItA Master</title>
<style>body{background:#0e1724;color:#e7f1ff;font:16px system-ui;margin:20px;max-width:900px}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#17263a;padding:18px;border-radius:12px}textarea{width:100%;height:95px;background:#182c43;color:white;border:1px solid #6595be;border-radius:8px;font:inherit}button{background:#3985df;border:0;border-radius:8px;color:white;padding:12px;margin-top:8px}progress{width:100%;height:24px}small{color:#a9bfd8}</style>
<h1>LupItA Master</h1><small>Misma sesión, mismo Director y contexto. Una solicitud a la vez.</small><progress id="bar" max="100" value="0"></progress><pre id="status">Conectando...</pre><pre id="result"></pre>
<form id="form"><textarea id="task" placeholder="Escribe una solicitud a Master" required maxlength="8000"></textarea><button id="send">Enviar a Master</button></form><p id="ack"></p>
<script>const token=__TOKEN__; async function refresh(){try{let r=await fetch('./api/state',{cache:'no-store',headers:{'X-Lupita-Token':token}});if(!r.ok)throw Error(r.status);let s=await r.json();document.querySelector('#status').textContent=s.text;document.querySelector('#result').textContent=s.result;document.querySelector('#bar').value=s.percent||0;}catch(e){document.querySelector('#status').textContent='Master no disponible: '+e.message;}}document.querySelector('#form').onsubmit=async e=>{e.preventDefault();let b=document.querySelector('#send');b.disabled=true;try{let r=await fetch('./api/task',{method:'POST',headers:{'Content-Type':'application/json','X-Lupita-Token':token},body:JSON.stringify({task:document.querySelector('#task').value})});let s=await r.json();document.querySelector('#ack').textContent=s.message;if(r.ok)document.querySelector('#task').value='';}catch(e){document.querySelector('#ack').textContent='No se confirmó el envío; revisa el estado antes de repetir.';}finally{b.disabled=false;}};refresh();setInterval(refresh,2000);</script></html>'''


def _failure_status(exc):
    diagnostic = (str(exc) + '\n' + str(getattr(exc, 'stderr', '') or ''))[:4000].casefold()
    if isinstance(exc, PermissionError) or any(value in diagnostic for value in (
            'access denied', 'access is denied', 'permission denied', 'acceso denegado',
            'os error 5', 'winerror 5', 'cannot open service control manager')):
        return 'NO VERIFICABLE / PERMISO', 'permission_denied'
    if isinstance(exc, subprocess.TimeoutExpired):
        return 'NO VERIFICABLE / TIEMPO', 'probe_timeout'
    if str(exc) == 'Tailscale no conectado':
        return 'TAILSCALE NO CONECTADO', 'tailscale_not_running'
    # An inaccessible daemon is not proof that the Windows service is stopped.
    return 'NO VERIFICABLE / SONDA', 'probe_failed'


def _previous_verified_endpoint(path):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
            return '', None
        previous = json.loads(path.read_text(encoding='utf-8-sig'))['sessions']['lupita']
        url = previous.get('last_verified_url')
        checked = previous.get('last_verified_at')
        if not url and previous.get('enabled') is True and previous.get('connection_status') in {'ready', 'connected'}:
            url, checked = previous.get('url'), previous.get('checked_at')
        parsed = urlsplit(url) if isinstance(url, str) and len(url) <= 500 else None
        if (not parsed or parsed.scheme != 'https' or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path != '/lupita-master/'):
            return '', None
        return url, checked if type(checked) in (int, float) else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return '', None


class RemoteControl:
    def __init__(self, workspace: Path, private_root: Path, inbox: queue.Queue):
        self.workspace, self.root, self.inbox = workspace, private_root, inbox
        self.token = secrets.token_urlsafe(32)
        self.url, self.login, self.result = '', '', ''
        self.server = None
        self.client_process = None
        self.client_recovery = {'attempted': False}
        self.output_lock = threading.Lock()
        self.status_lock = threading.Lock()
        self.closing = False
        self.console = ''

    def capture(self, stream):
        owner = self
        class Mirror:
            def write(self, text):
                with owner.output_lock:
                    owner.console = (owner.console + text)[-22000:]
                return stream.write(text)
            def flush(self):
                return stream.flush()
            def __getattr__(self, name):
                return getattr(stream, name)
        return Mirror()

    def mark(self, enabled, detail, reason_code=None):
        with self.status_lock:
            if enabled and self.closing:
                return
            path = self.root / 'runtime' / 'remote-control.json'
            previous_url, previous_checked = _previous_verified_endpoint(path)
            checked = time.time()
            verified_url = self.url if enabled else previous_url
            save_json(path, {'sessions': {'lupita': {
                'enabled': enabled, 'url': self.url if enabled else verified_url,
                'url_verification': 'current' if enabled else 'historical_only' if verified_url else 'not_verified',
                'last_verified_url': verified_url,
                'last_verified_at': checked if enabled else previous_checked,
                'connection_status': detail, 'reason_code': reason_code,
                'client_recovery': self.client_recovery,
                'pid': os.getpid(), 'checked_at': checked}}})

    def _start_client_enabled(self):
        path = self.root / 'config' / 'launch.json'
        if not path.exists():
            return False
        if path.stat().st_size > 65536:
            raise ValueError('Configuración de Remote Control demasiado grande')
        configured = json.loads(path.read_text(encoding='utf-8-sig')).get('master_remote_start_client', False)
        if type(configured) is not bool:
            raise ValueError('master_remote_start_client debe ser booleano')
        return configured

    def _recover_client(self, binary, status):
        if (not _IS_WINDOWS or status.get('BackendState') != 'NoState'
                or status.get('HaveNodeKey') is not True or not self._start_client_enabled()):
            return status
        client = Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'Tailscale' / 'tailscale-ipn.exe'
        if not client.is_file() or client.resolve() != client.absolute():
            raise FileNotFoundError('Cliente oficial Tailscale no disponible en Program Files')
        deadline = time.monotonic() + 8
        if self.client_process is None or self.client_process.poll() is not None:
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = subprocess.SW_HIDE
            self.client_process = subprocess.Popen(
                [str(client)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, startupinfo=startup,
                creationflags=subprocess.CREATE_NO_WINDOW)
            self.client_recovery = {'attempted': True, 'status': 'client_started'}
        else:
            self.client_recovery = {'attempted': False, 'status': 'existing_client_process'}
        # The installed client owns its lifetime; this bounded poll does not create a worker thread.
        for _ in range(12):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            status = json.loads(subprocess.run(
                [binary, 'status', '--json'], capture_output=True, text=True,
                timeout=min(2, remaining), check=True).stdout)
            if status.get('BackendState') != 'NoState':
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.5, remaining))
        self.client_recovery['backend_running'] = status.get('BackendState') == 'Running'
        return status

    def start(self):
        if self.server is not None:
            return self.url
        with self.status_lock:
            self.closing = False
        self.client_recovery = {'attempted': False}
        binary = shutil.which('tailscale') or str(Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'Tailscale' / 'tailscale.exe')
        try:
            status = json.loads(subprocess.run([binary, 'status', '--json'], capture_output=True, text=True, timeout=6, check=True).stdout)
            status = self._recover_client(binary, status)
            if status.get('BackendState') != 'Running':
                raise RuntimeError('Tailscale no conectado')
            node = status['Self']
            self.login = status['User'][str(node['UserID'])]['LoginName']
            domain = node['DNSName'].rstrip('.')
            self.url = 'https://' + domain + '/lupita-master/'
            self.server = ThreadingHTTPServer(('127.0.0.1', 8767), self.handler())
            self.server.daemon_threads = True
            threading.Thread(target=self.server.serve_forever, daemon=True).start()
            command = [binary, 'serve', '--bg', '--https=443', '--set-path=/lupita-master', 'http://127.0.0.1:8767']
            result = subprocess.run(command, capture_output=True, text=True, timeout=8)
            if result.returncode:
                raise subprocess.CalledProcessError(result.returncode, command, result.stdout, result.stderr)
            self.mark(True, 'ready')
            return self.url
        except Exception as exc:
            if self.server:
                self.server.shutdown()
                self.server.server_close()
                self.server = None
            self.url = ''
            detail, reason = _failure_status(exc)
            self.mark(False, detail, reason)
            return ''

    def close(self):
        with self.status_lock:
            self.closing = True
        try:
            if self.server:
                self.server.shutdown()
                self.server.server_close()
                self.server = None
        finally:
            self.mark(False, 'Master cerrada')

    def handler(self):
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, value, kind='application/json'):
                data = value.encode() if isinstance(value, str) else json.dumps(value, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header('Content-Type', kind + '; charset=utf-8')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('X-Frame-Options', 'DENY')
                self.end_headers()
                self.wfile.write(data)

            def authenticated(self, api=False):
                if self.client_address[0] != '127.0.0.1' or not owner.login:
                    return False
                if self.headers.get('Tailscale-User-Login') != owner.login:
                    return False
                if api and not hmac.compare_digest(self.headers.get('X-Lupita-Token', ''), owner.token):
                    return False
                return True

            def do_GET(self):
                path = urlsplit(self.path).path
                if path.endswith('/api/state'):
                    if not self.authenticated(True):
                        return self.reply(403, {'message': 'Acceso restringido al propietario'})
                    data = snapshot(owner.workspace)
                    owner.mark(True, 'ready')
                    with owner.output_lock:
                        log = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', owner.console)
                    return self.reply(200, {'text': 'Master conectada. Estado de la solicitud:\n' + render(data), 'percent': data.get('percent'), 'result': log or owner.result[-12000:]})
                if not self.authenticated():
                    return self.reply(403, 'Usa el acceso Tailscale del propietario.', 'text/plain')
                return self.reply(200, HTML.replace('__TOKEN__', json.dumps(owner.token)), 'text/html')

            def do_POST(self):
                if not urlsplit(self.path).path.endswith('/api/task') or not self.authenticated(True):
                    return self.reply(403, {'message': 'Acceso restringido'})
                origin = self.headers.get('Origin')
                if origin and origin != 'https://' + urlsplit(owner.url).netloc:
                    return self.reply(403, {'message': 'Origen no permitido'})
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 34000:
                        raise ValueError()
                    task = json.loads(self.rfile.read(size)).get('task')
                    if not isinstance(task, str) or not task.strip() or len(task) > 8000:
                        raise ValueError()
                    if owner.inbox.qsize() >= 4:
                        return self.reply(429, {'message': 'Master tiene solicitudes en espera'})
                    delivery = uuid.uuid4().hex
                    save_json(owner.root / 'runtime' / 'remote-inbox' / (delivery + '.json'),
                              {'id': delivery, 'task': task.strip(), 'state': 'queued', 'created_at': time.time()})
                    owner.inbox.put((f'remote:{delivery}', task.strip()))
                    return self.reply(202, {'message': 'Recibido por esta Master. Consulta el progreso antes de repetir.'})
                except (ValueError, TypeError, AttributeError):
                    return self.reply(400, {'message': 'Solicitud inválida'})
        return Handler
