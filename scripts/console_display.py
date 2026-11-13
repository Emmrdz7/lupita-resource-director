"""Project console presentation from local receipts, with no provider refresh.

The caller verifies the release before constructing this view.  Display modules
are loaded from that release, never through another project's sys.path.  All
mutable observations are cached briefly; repaint only recalculates formatting.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
import types


MAX_JSON = 2 * 1024 * 1024
MAX_DB = 64 * 1024 * 1024
ANSI = re.compile(r'\x1b\[[0-9;]*m')


def _plain(path):
    path = Path(path).absolute()
    if path.resolve() != path:
        raise ValueError('Redirected display source')
    for part in (path, *path.parents):
        if part.is_symlink() or getattr(part, 'is_junction', lambda: False)():
            raise ValueError('Redirected display source')
    return path


def _read(path):
    try:
        path = _plain(path)
        if path.stat().st_size > MAX_JSON:
            return {}
        value = json.loads(path.read_text(encoding='utf-8-sig'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _module(path):
    path = _plain(path)
    if path.stat().st_size > MAX_JSON:
        raise ValueError('Display module exceeds limit')
    module = types.ModuleType('_console_display_' + hashlib.sha256(str(path).encode()).hexdigest()[:16])
    module.__file__ = str(path)
    # Compile verified-release bytes directly: importing must not create pyc.
    exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
    return module


def _database(path):
    path = _plain(path)
    if not path.is_file() or path.stat().st_size > MAX_DB:
        raise ValueError('Unavailable display database')
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.05)
    deadline = time.monotonic() + 0.1
    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    return db


def _director_summary(private):
    """Mirror the read-only evidence counters, without importing the director."""
    try:
        with closing(_database(private / 'jev/director.sqlite')) as db:
            rows = [json.loads(row[0]) for row in db.execute(
                'SELECT record FROM decisions ORDER BY created DESC LIMIT 500')]
            recent = list(db.execute('SELECT decision_id,record FROM outcomes '
                                     'ORDER BY created DESC,rowid DESC LIMIT 2000'))
            outcomes = {row[0]: json.loads(row[1]) for row in reversed(recent)}
        selected = [row for row in rows if row.get('status') == 'selected']
        ids = {row.get('decision_id') for row in selected}
        return {'decisions': len(rows), 'selected': len(selected), 'outcomes': len(outcomes),
                'learning_examples': sum(row.get('verification') == 'verified_passed'
                    and bool(row.get('verification_evidence_sha256')) and row.get('exit_code') == 0
                    for key, row in outcomes.items() if key in ids),
                'learning_feedback': len(outcomes),
                'learned_shadow_predictions': sum((row.get('shadow_learning') or {}).get('prediction_source')
                    == 'learned_teacher_choices' for row in selected)}
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        return {}  # Missing evidence is not an invented zero.


def _jev_local(control, project):
    try:
        with closing(_database(control / 'runtime/jev-routing-usage.sqlite')) as db:
            if db.execute('PRAGMA user_version').fetchone()[0] != 1:
                return {}
            row = db.execute("SELECT count(*),sum(outcome='success'),sum(total_tokens),"
                             'sum(input_tokens IS NULL OR output_tokens IS NULL),max(started_at) '
                             'FROM calls WHERE project=?', (project,)).fetchone()
        return {'project': project, 'available': True, 'calls': row[0], 'successes': row[1] or 0,
                'reported_total_tokens': row[2], 'calls_without_token_usage': row[3] or 0,
                'last_call_at': row[4]}
    except (OSError, ValueError, sqlite3.Error):
        return {}


def _last_selected(path, project):
    """Read only a bounded tail; a peer's or reserved request is not a selection."""
    try:
        path = _plain(path)
        with path.open('rb') as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - 131072))
            data = stream.read(131072)
        lines = data.decode('utf-8', errors='replace').splitlines()
        for line in reversed(lines if size <= 131072 else lines[1:]):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get('project') == project and row.get('event') == 'started':
                selected = row.get('selected')
                return selected if isinstance(selected, dict) else {}
    except (OSError, ValueError):
        pass
    return {}


def _clean(value, limit=120):
    return ''.join(c for c in str(value or '') if ord(c) >= 32 and ord(c) != 127)[:limit]


def _fit_ansi(text, width):
    """Wrap terminal cells without dropping text, SGR, or Unicode graphemes."""
    from wcwidth import iter_graphemes, wcswidth
    width = max(1, int(width))
    output = []
    for line in text.split('\n'):
        rendered = []
        cells = 0
        index = 0
        while index < len(line):
            match = ANSI.match(line, index)
            if match:
                rendered.append(match.group())
                index = match.end()
                continue
            following = ANSI.search(line, index)
            end = following.start() if following else len(line)
            segment = ''.join(char for char in line[index:end] if ord(char) >= 32 and ord(char) != 127)
            for grapheme in iter_graphemes(segment):
                amount = max(0, wcswidth(grapheme))
                while cells and cells + amount > width:
                    # SGR remains active across a soft wrap.  Reset only at the
                    # logical line end, so continuation text retains its color.
                    # Prefer a word boundary to keep percentages and reset
                    # times intact.  Preserve even the boundary whitespace.
                    boundary = next((offset + 1 for offset in range(len(rendered) - 1, -1, -1)
                                     if rendered[offset].isspace()), len(rendered))
                    output.append(''.join(rendered[:boundary]))
                    rendered = rendered[boundary:]
                    cells = max(0, wcswidth(ANSI.sub('', ''.join(rendered))))
                # A wide glyph in a one-cell viewport cannot fit; preserve it
                # atomically rather than deleting it or splitting its marks.
                rendered.append(grapheme)
                cells += amount
            index = end
        output.append(''.join(rendered) + ('\x1b[0m' if '\x1b[' in line else ''))
    return '\n'.join(output)


def _remote_for_display(remote, project):
    """Only a locally verified connection may expose a usable remote URL."""
    sessions = remote.get('sessions', {}) if isinstance(remote, dict) else {}
    row = sessions.get(project, {}) if isinstance(sessions, dict) else {}
    row = dict(row) if isinstance(row, dict) else {}
    if row.get('enabled') is not True or row.get('connection_status') != 'connected':
        row.update(enabled=False, url=None)
    return {'sessions': {project: row}}


class ConsoleDisplay:
    def __init__(self, descriptor, release, control=None, *, ttl=2.0, color=True):
        self.descriptor = dict(descriptor)
        self.project = descriptor['id']
        if not isinstance(self.project, str) or not re.fullmatch(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*', self.project):
            raise ValueError('Invalid display project')
        self.control = _plain(control or descriptor['control_root_ref'])
        self.private = self.control / 'projects' / self.project
        if (_plain(descriptor['control_root_ref']) != self.control
                or _plain(descriptor['config_dir']) != self.private / 'config'):
            raise ValueError('Display project identity mismatch')
        self.release = _plain(release)
        self.ttl = max(0.1, float(ttl))
        self.color = color
        self._observed = None
        self._snapshot = {}
        self.formatter = _module(self.release / 'statusline/usage_status.py')
        self.jev = _module(self.release / 'statusline/private_jev_status.py')
        self.memory = _module(self.release / 'statusline/private_memory_status.py')
        # Each display owns its formatter module; no process-global mutation.
        self.formatter.CODEX_ACCOUNTS_PATH = self.control / 'config/codex-accounts.json'
        self.formatter.disabled_accounts = lambda: self._snapshot.get('retired', set())

    def _load(self):
        formatter = self.formatter
        try:
            bridge = formatter.bridge_snapshot(self.control / 'web-chat-bridge')
        except Exception:
            bridge = {}
        remote = _read(self.private / 'runtime/remote-control.json')
        # The sealed observer only checks local receipts and the registered PID.
        # If it cannot verify the connection, never claim an old URL is live.
        try:
            observer = _module(self.release / 'statusline/remote_observer.py')
            remote = observer.observe_remote(remote, self.project, self.private)
        except (OSError, ValueError, AttributeError):
            rows = remote.get('sessions', {})
            row = rows.get(self.project, {}) if isinstance(rows, dict) else {}
            row = dict(row) if isinstance(row, dict) else {}
            remote = {'sessions': {self.project: {**row, 'enabled': False, 'connection_status': 'unknown'}}}
        remote = _remote_for_display(remote, self.project)
        cfg = _read(self.private / 'config/jev.json') or _read(self.control / 'config/jev.json')
        mode = str(cfg.get('mode', 'unknown')).upper() if cfg.get('enabled') is True else 'OFF'
        try:
            memory = self.memory.obsidian_text(self.private, self.project)
        except (OSError, ValueError, TypeError, AttributeError):
            memory = 'SIN LECTURA'
        accounts = _read(self.control / 'config/codex-accounts.json').get('accounts', {})
        accounts = accounts if isinstance(accounts, dict) else {}
        self._snapshot = {
            'retired': {key for key, row in accounts.items()
                        if isinstance(row, dict) and row.get('enabled') is False},
            'usage': _read(self.control / 'config/usage.json'),
            'cache': _read(self.control / 'runtime/resource-windows.json'),
            'remote': remote, 'bridge': bridge, 'jev': 'JEV: ' + mode, 'obsidian': memory,
            'jev_usage': _read(self.control / 'runtime/jev-usage.json'),
            'local_usage': _jev_local(self.control, self.project),
            'director_config': _read(self.private / 'config/jev-director.json'),
            'director_summary': _director_summary(self.private),
            'selected': _last_selected(self.private / 'runtime/recovery-console/history.jsonl', self.project),
        }

    def _cached(self):
        now = time.monotonic()
        if self._observed is None or now - self._observed >= self.ttl or now < self._observed:
            self._load()
            self._observed = now
        return self._snapshot

    def selection_line(self, selected=None, *, width=120):
        try:
            selected = self._cached().get('selected', {}) if selected is None else selected
            selected = selected if isinstance(selected, dict) else {}
            model = _clean(selected.get('model'))
            effort = _clean(selected.get('effort'))
            detail = ('Último modelo registrado: ' + model + (' (' + effort + ')' if effort else '')
                      if model else 'Modelo: Jev selecciona por tarea')
            return _fit_ansi(detail, max(1, int(width)))
        except Exception:
            return 'Modelo: sin lectura local'

    def header(self, selected=None, *, width=120):
        text = ('  ▄▀▀▄   LupItA · ' + self.project.upper() + '\n'
                ' ▀▀▀▀▀▀  ' + _clean(self.descriptor.get('root'), 400) + '\n'
                '         ' + self.selection_line(selected, width=width))
        return _fit_ansi(text, max(1, int(width)))

    def render(self, width=120, now=None):
        try:
            state = self._cached()
            width = max(1, int(width))
            payload = {'terminal_width': width, 'workspace': {'project_dir': self.descriptor['root']}}
            formatter = types.SimpleNamespace(**vars(self.formatter))
            color = self.color is not False and self.formatter.supports_color(payload, stdout_isatty=True)
            formatter.render_footer = lambda *args, **kwargs: self.formatter.render_footer(
                *args, **kwargs, now=now, color=color)
            # Pass every receipt explicitly; formatter defaults never select
            # another project's metadata or initiate collection.
            rendered = self.jev.render_scoped_footer(
                formatter, self.project, state['local_usage'], payload,
                state['usage'], state['cache'], state['remote'], state['bridge'],
                jev=state['jev'], obsidian=state['obsidian'], jev_usage=state['jev_usage'],
                director_config=state['director_config'], director_summary=state['director_summary'])
            if self.color is False:
                rendered = ANSI.sub('', rendered)
            return _fit_ansi(rendered, width)
        except Exception:
            return _fit_ansi('POOL ' + self.project.upper() + ': lectura local no disponible', max(1, int(width)))
