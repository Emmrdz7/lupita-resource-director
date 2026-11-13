"""Optional integrated web advice, separate from certified local execution.

Only the explicit brief supplied by the owning CLI is sent. This module never
reads project memory, task files, profiles, authentication or other CLI context.
The existing sealed broker verifies visible account/profile before every send.
Unknown effects preserve one UUID and are never automatically resubmitted.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from functools import wraps
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import uuid

ADVISORS = ('chatgpt-personal', 'deepseek')
SOURCES = {'chatgpt-personal': 'chatgpt_personal', 'deepseek': 'deepseek'}
RETIRED_ADVISORS = frozenset({'chatgpt-enterprise-standard', 'chatgpt-enterprise-premium'})
PROJECTS = ('rpminc', 'personal', 'station', 'tcna')
PROJECT_ID = re.compile(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*\Z', re.ASCII)
EXCLUDED_IDS = {'trr', 'therealreal', 'con', 'prn', 'aux', 'nul',
                *('com'+str(i) for i in range(1, 10)), *('lpt'+str(i) for i in range(1, 10))}
DEFAULT_POLICY = {
    'schema': 1, 'enabled': False, 'authorized_projects': list(PROJECTS),
    'max_prompt_bytes': 6000, 'timeout_seconds': 120,
    'max_hourly_attempts': 8, 'max_daily_attempts': 40,
    'max_hourly_per_advisor': 4, 'max_daily_per_project': 20,
    'max_inflight': 1, 'identity_observation_ttl_seconds': 86400,
    'failure_cooldown_seconds': 600, 'require_explicit_brief_authorization': True,
    'automatic_task_kinds': ['research', 'reasoning', 'planning', 'architecture', 'review', 'coding', 'algorithm', 'math'],
    'note': 'Limits count courier attempts, not web allowance, dollars or tokens. Advice is never independent verification.'
}
_TAG = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}\Z')
_EMAIL = re.compile(r'[a-z0-9][a-z0-9._%+\-]{0,63}@[a-z0-9.-]+\.[a-z]{2,63}\Z')
_SECRETS = [re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----'),
            re.compile(r'\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b'),
            re.compile(r'\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b'),
            re.compile(r'\b(?:password|passwd|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|client[_ -]?secret|cookie)\s*[:=]\s*["\']?[^\s"\']{6,}', re.I)]


class BridgeDirectorError(ValueError):
    pass


def _audited_bridge(function):
    """Join Bridge outcomes to the project timeline without retaining advice."""
    @wraps(function)
    def wrapper(*args, **kwargs):
        started = time.monotonic()
        result = function(*args, **kwargs)
        try:
            from .service_telemetry import active_correlation, record, safe_token
            task_id = kwargs.get('task_id')
            advisor = result.get('selected_advisor') if isinstance(result, dict) else None
            activity = result.get('activity', {}) if isinstance(result, dict) else {}
            record('bridge', 'advice_finished',
                   correlation_id=active_correlation(str(task_id) if task_id else None),
                   request_id=safe_token(result.get('request_id')) if isinstance(result, dict) and result.get('request_id') else None,
                   advisor=safe_token(advisor) if advisor else None,
                   status=safe_token(result.get('status', 'unknown')) if isinstance(result, dict) else 'unknown',
                   reason_code=safe_token(result.get('reason', 'unknown')) if isinstance(result, dict) else 'unknown',
                   duration_ms=round(max(0.0, time.monotonic() - started) * 1000),
                   send_count=int(activity.get('requests_submitted', 0)) if isinstance(activity, dict) else 0,
                   response_count=int(activity.get('responses_completed', 0)) if isinstance(activity, dict) else 0)
        except Exception:
            pass
        return result
    return wrapper


def valid_project_id(value):
    return (isinstance(value, str) and len(value) <= 48 and PROJECT_ID.fullmatch(value) is not None
            and value not in EXCLUDED_IDS)


def _hash(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _plain(path):
    path = Path(os.path.abspath(path))
    for item in [*reversed(path.parents), path]:
        if item.exists():
            s = item.lstat()
            if item.is_symlink() or getattr(s, 'st_file_attributes', 0) & 0x400:
                raise BridgeDirectorError('Redirected bridge paths are not supported')
    return path


def _read(path):
    value = json.loads(_plain(path).read_text(encoding='utf-8-sig'))
    if not isinstance(value, dict):
        raise BridgeDirectorError('Invalid bridge configuration')
    return value


def normalize_policy(raw=None):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict) or set(raw) - set(DEFAULT_POLICY):
        raise BridgeDirectorError('Invalid bridge director policy fields')
    p = {**DEFAULT_POLICY, **raw}
    if p['schema'] != 1 or type(p['enabled']) is not bool or type(p['require_explicit_brief_authorization']) is not bool:
        raise BridgeDirectorError('Invalid bridge director policy')
    bounds = {'max_prompt_bytes': (256, 9000), 'timeout_seconds': (30, 600),
              'max_hourly_attempts': (1, 100), 'max_daily_attempts': (1, 1000),
              'max_hourly_per_advisor': (1, 100), 'max_daily_per_project': (1, 1000),
              'max_inflight': (1, 1), 'identity_observation_ttl_seconds': (60, 86400),
              'failure_cooldown_seconds': (60, 86400)}
    for key, (lo, hi) in bounds.items():
        if type(p[key]) is not int or not lo <= p[key] <= hi:
            raise BridgeDirectorError('Invalid bridge director limit: ' + key)
    if (not isinstance(p['authorized_projects'], list)
            or not all(valid_project_id(value) for value in p['authorized_projects'])
            or len(set(p['authorized_projects'])) != len(p['authorized_projects'])
            or not isinstance(p['automatic_task_kinds'], list)
            or not set(p['automatic_task_kinds']) <= set(DEFAULT_POLICY['automatic_task_kinds'])):
        raise BridgeDirectorError('Invalid bridge director scope')
    return p


def _time(value):
    try:
        moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return moment.timestamp() if moment.tzinfo else None
    except (ValueError, TypeError, AttributeError):
        return None


def _result(status, reason, **extra):
    return {'schema': 1, 'status': status, 'reason': reason, 'role': 'advisory',
            'verified': False, 'advice_untrusted': True, 'web_quota_remaining': None,
            'web_quota_status': 'not_exposed', 'savings_proven': False,
            'effect': 'not_sent', 'request_id': None, 'selected_advisor': None,
            'provider': None, 'actual_identity_evidence': None, 'actual_web_model': None,
            'courier_usage': None, 'elapsed_seconds': 0.0, 'advice': None,
            'activity': {'requests_submitted': 0, 'responses_completed': 0}, **extra}


def fast_path(mode, complexity, task_kind):
    return mode in {'meeting', 'browser'} or task_kind in {'browser', 'meeting', 'trivial'} or complexity == 'simple'


def _native_verifier(root):
    """Load the shared receipt verifier only from the installed sealed broker."""
    root = _plain(root)
    path = _plain(root / 'devtools_receipts.py')
    manifest = _read(_plain(root / 'manifest.json'))
    rows = [row for row in manifest.get('files', []) if isinstance(row, dict)
            and row.get('path') == 'devtools_receipts.py']
    if (len(rows) != 1 or not path.is_file() or path.stat().st_size > 131072
            or hashlib.sha256(path.read_bytes()).hexdigest() != rows[0].get('sha256')):
        raise BridgeDirectorError('Native receipt verifier is not sealed')
    spec = importlib.util.spec_from_file_location('_sealed_native_bridge_receipts', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _native_receipt_valid(raw, config, root=None):
    if config.get('transport') != 'chrome-devtools-mcp':
        return False
    try:
        if root is None:
            from .config import control_root
            root = control_root() / 'web-chat-bridge'
        return _native_verifier(root).validate_native_receipt(raw, config, bridge_root=root) is True
    except (OSError, ValueError, TypeError, AttributeError, ImportError):
        return False


def _source_transport_valid(raw, config, root=None):
    source = raw.get('source') or {}
    if not isinstance(source, dict) or source.get('browser_family') != 'chrome':
        return False
    if config.get('transport') == 'chrome-devtools-mcp':
        return _native_receipt_valid(raw, config, root)
    return (source.get('provider') == 'codex-cua-extension'
            and source.get('extension_instance_id') == config['binding'].get('extension_instance_id')
            and source.get('profile_name') in (None, config['binding'].get('profile_name')))


def transport_health(root, now=None, *, config=None):
    """Read browser access proof; an old denial requires explicit revalidation."""
    if isinstance(config, dict) and config.get('transport') == 'chrome-devtools-mcp':
        try:
            result = _native_verifier(root).read_native_transport_health(config, bridge_root=root, now=now)
            if isinstance(result, dict):
                return result
        except (OSError, ValueError, TypeError, AttributeError, ImportError):
            pass
        return {'status': 'native_transport_unverified', 'fresh': False}
    path = _plain(Path(root) / 'runtime/transport-health.json')
    try:
        if not path.is_file() or path.stat().st_size > 4096:
            return {}
        value = _read(path)
        stamp = _time(value.get('observed_at'))
        current = time.time() if now is None else float(now)
        if (type(value.get('schema')) is not int or value['schema'] != 1
                or value.get('status') not in {'browser_access_disabled', 'ready'}
                or value.get('evidence_source') != 'cua_get_state'
                or not isinstance(value.get('proof_sha256'), str)
                or not re.fullmatch('[a-f0-9]{64}', value['proof_sha256'])
                or stamp is None or current - stamp < 0):
            return {}
        return {key: value[key] for key in ('schema', 'status', 'observed_at', 'evidence_source', 'proof_sha256')} | {'fresh': current - stamp <= 900}
    except (OSError, ValueError, TypeError, OverflowError):
        return {}


def plan_advice(*, project, task_kind, complexity, mode, risk='normal', config,
                observations=None, history=None, policy=None, now=None, transport_state=None):
    """Pure policy. Scores are declared preferences, never quality benchmarks."""
    p = normalize_policy(policy)
    if fast_path(mode, complexity, task_kind):
        return _result('skipped', 'fast_path_local')
    if not p['enabled']:
        return _result('skipped', 'bridge_director_disabled')
    if config.get('transport') == 'chrome-devtools-mcp' and (
            not isinstance(transport_state, dict) or transport_state.get('status') != 'ready'
            or transport_state.get('fresh') is not True):
        return _result('blocked', 'native_transport_not_verified',
                       transport_observed_at=(transport_state or {}).get('observed_at'))
    if isinstance(transport_state, dict) and transport_state.get('status') == 'browser_access_disabled':
        return _result('blocked', 'browser_access_disabled' if transport_state.get('fresh') else 'browser_access_revalidation_required',
                       transport_observed_at=transport_state.get('observed_at'))
    if not valid_project_id(project) or project not in p['authorized_projects'] or config.get('allowed_projects') != [project]:
        return _result('blocked', 'project_not_authorized')
    if task_kind not in p['automatic_task_kinds'] or complexity not in {'normal', 'medium', 'complex', 'critical'}:
        return _result('skipped', 'task_does_not_need_web_advice')
    now = time.time() if now is None else float(now)
    observations = observations or {}
    history = history or []
    targets = config.get('advisors', {})
    if not isinstance(targets, dict) or set(targets) - (set(ADVISORS) | RETIRED_ADVISORS):
        return _result('blocked', 'invalid_advisor_registry')
    binding = config.get('binding', {})
    if (binding.get('browser_family') != 'chrome' or not binding.get('profile_name')
            or (config.get('transport') != 'chrome-devtools-mcp' and not binding.get('extension_instance_id'))):
        return _result('blocked', 'browser_identity_unbound')
    candidates = []
    for advisor in ADVISORS:
        target = targets.get(advisor, {})
        provider = 'deepseek' if advisor == 'deepseek' else 'chatgpt'
        if target.get('enabled') is not True or target.get('provider') != provider:
            continue
        if provider == 'chatgpt':
            expected = target.get('expected_email')
            if not isinstance(expected, str) or not _EMAIL.fullmatch(expected) or not target.get('account_menus'):
                continue
        observed = observations.get(SOURCES[advisor], {})
        if not isinstance(observed, dict):
            observed = {}
        if provider == 'chatgpt' and observed.get('account_email') not in (None, target.get('expected_email')):
            continue
        if observed.get('status') in {'rate_limited', 'needs_user_auth', 'profile_mismatch', 'unassigned'}:
            continue
        stamp = _time(observed.get('observed_at'))
        fresh = stamp is not None and 0 <= now-stamp <= p['identity_observation_ttl_seconds']
        attempts = [r for r in history if r.get('advisor') == advisor and now-r.get('started', 0) <= 3600]
        failures = [r for r in attempts if r.get('status') in {'unknown_effect', 'pending', 'needs_user_auth', 'rate_limited', 'blocked'}
                    and now-r.get('started', 0) <= p['failure_cooldown_seconds']]
        if failures or len(attempts) >= p['max_hourly_per_advisor']:
            continue
        preference = 0
        if task_kind in {'algorithm', 'math', 'reasoning'} and advisor == 'deepseek': preference += 35
        if task_kind in {'research', 'planning', 'architecture', 'review', 'coding'} and advisor == 'chatgpt-personal': preference += 30
        completed = [r for r in history if r.get('advisor') == advisor and r.get('status') == 'ready'
                     and type(r.get('elapsed')) in (int, float) and 0 < r['elapsed'] < 600]
        latency = sum(r['elapsed'] for r in completed[-5:])/len(completed[-5:]) if completed else None
        score = preference + (8 if fresh else 0) - 12*len(attempts) - (min(latency, 180)/20 if latency else 0)
        candidates.append({'advisor': advisor, 'provider': provider, 'score': round(score, 3),
                           'identity_observation_fresh': fresh, 'requires_live_identity_verification': True,
                           'observed_latency_seconds': round(latency, 3) if latency else None,
                           'hourly_courier_attempts': len(attempts), 'web_quota': 'not_exposed',
                           'preference_basis': 'configured task fit, recent courier activity and observed latency; not a model quality benchmark'})
    if not candidates:
        return _result('blocked', 'no_eligible_web_advisor')
    candidates.sort(key=lambda r: (-r['score'], ADVISORS.index(r['advisor'])))
    return _result('selected', 'eligible_substantial_web_advice', selected_advisor=candidates[0]['advisor'],
                   provider=candidates[0]['provider'], candidates=candidates, latency_bound_seconds=p['timeout_seconds'])


def advisory_modes(config, advisor):
    """Configured eligibility only; every invocation still verifies visible UI."""
    provider = 'deepseek' if advisor == 'deepseek' else 'chatgpt'
    supported = ['chat'] if provider == 'deepseek' else ['chat', 'pro', 'deep-research']
    if config.get('transport') == 'chrome-devtools-mcp':
        configured = config.get('devtools', {}).get('enabled_modes', {})
        enabled = configured.get(provider, ['chat']) if isinstance(configured, dict) else []
        return [mode for mode in supported if isinstance(enabled, list) and mode in enabled]
    return supported


def advisory_catalog(project, mode, *, root=None, policy_path=None):
    """Read-only operational catalogue for Jev; no browser, memory or model calls."""
    if mode in {'meeting', 'browser'}:
        return {'enabled': False, 'reason': 'fast_path_local', 'advisors': {}}
    try:
        from .config import config_dir, control_root
        root = _plain(root or control_root() / 'web-chat-bridge')
        policy = normalize_policy(_read(policy_path or config_dir() / 'bridge-director.json'))
        if not policy['enabled'] or project not in policy['authorized_projects']:
            return {'enabled': False, 'reason': 'project_bridge_disabled', 'advisors': {}}
        config = _read(root / (project + '.json'))
        observation_path = root / 'runtime' / 'web-observations.json'
        observations = _read(observation_path).get('sources', {}) if observation_path.exists() else {}
        # Ranking is only an observation here. Jev receives every eligible advisor.
        planned = plan_advice(project=project, task_kind='reasoning', complexity='complex',
                              mode=mode, config=config, policy=policy, observations=observations,
                              transport_state=transport_health(root, config=config))
        descriptions = {
            'chatgpt-personal': 'Nonurgent substantial research, source comparison, architecture, planning and synthesis of bounded project context. Ask for evidence and links; web model/research tools are only those visibly available, never assumed.',
            'deepseek': 'Independent technical reasoning, mathematical or algorithmic analysis, debugging hypotheses and alternative approaches. Advice needs local verification; never a refusal, safety or permission bypass.',
        }
        native = config.get('transport') == 'chrome-devtools-mcp'
        advisor_modes = {row['advisor']: advisory_modes(config, row['advisor']) for row in planned.get('candidates', [])}
        supported_modes = [value for value in ('chat', 'pro', 'deep-research') if any(value in modes for modes in advisor_modes.values())]
        return {'enabled': planned['status'] == 'selected', 'reason': planned['reason'],
                'advisors': {row['advisor']: descriptions[row['advisor']]
                             for row in planned.get('candidates', [])},
                'timeout_seconds': policy['timeout_seconds'], 'max_prompt_bytes': policy['max_prompt_bytes'],
                'supported_modes': supported_modes, 'advisor_modes': advisor_modes,
                'mode_purpose': {'chat':'Bounded ordinary advice; DeepSeek DeepThink remains within chat.',
                    'pro':'ChatGPT actual Pro power selection for demanding nonurgent analysis; no silent downgrade.',
                    'deep-research':'ChatGPT actual research tool for extensive source-backed investigation; durable plan/start/collect phases.'},
                'mode_availability': 'Only configured eligible modes are offered. Every requested UI mode still requires fresh observed availability; subscription, configuration and Work UI are not mode proof.',
                'web_quota': 'not_exposed', 'identity_checked_before_send': True,
                'guidance': 'Use at most one advisor when substantial nonurgent analysis benefits from it. None for simple edits, live meetings, urgent operations, direct browser actions or purely local facts. Preserve the local executor for actions and verification. Do not rotate advisors to evade refusal, account limits or permissions.'}
    except Exception:
        return {'enabled': False, 'reason': 'bridge_catalog_unavailable', 'advisors': {}}


class SharedAdviceStore:
    """Cross-CLI courier budget and idempotency, metadata only."""
    def __init__(self, path):
        self.path = _plain(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS attempts (task_key TEXT PRIMARY KEY, brief_hash TEXT NOT NULL, project TEXT NOT NULL, advisor TEXT NOT NULL, request_id TEXT NOT NULL, started REAL NOT NULL, lease_until REAL NOT NULL, status TEXT NOT NULL, elapsed REAL, result_meta TEXT)')

    def db(self):
        _plain(self.path)
        c = sqlite3.connect(self.path, timeout=1)
        c.row_factory = sqlite3.Row
        return closing(c)

    def history(self, now):
        with self.db() as c:
            return [dict(r) for r in c.execute('SELECT advisor,project,started,status,elapsed FROM attempts WHERE started>=?', (now-86400,))]

    def lookup(self, project, task_id, brief):
        with self.db() as c:
            prior = c.execute('SELECT * FROM attempts WHERE task_key=?', (_hash(project+'\0'+task_id),)).fetchone()
            return {'existing': dict(prior), 'brief_matches': prior['brief_hash'] == _hash(brief)} if prior else None

    def reserve(self, project, task_id, brief, selection, p, now):
        key = _hash(project+'\0'+task_id)
        brief_hash = _hash(brief)
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            prior = c.execute('SELECT * FROM attempts WHERE task_key=?', (key,)).fetchone()
            if prior:
                c.rollback()
                return {'existing': dict(prior), 'brief_matches': prior['brief_hash'] == brief_hash}
            # Expired in-flight attempts stay uncertain; never erase or refund them.
            c.execute("UPDATE attempts SET status='unknown_effect' WHERE status='running' AND lease_until<?", (now,))
            daily = c.execute('SELECT project,advisor,started,status,lease_until FROM attempts WHERE started>=?', (now-86400,)).fetchall()
            reason = None
            if len(daily) >= p['max_daily_attempts']: reason = 'shared_daily_courier_budget'
            if sum(r['started'] >= now-3600 for r in daily) >= p['max_hourly_attempts']: reason = 'shared_hourly_courier_budget'
            if sum(r['project'] == project for r in daily) >= p['max_daily_per_project']: reason = 'project_daily_courier_budget'
            if sum(r['advisor'] == selection['selected_advisor'] and r['started'] >= now-3600 for r in daily) >= p['max_hourly_per_advisor']: reason = 'advisor_hourly_courier_budget'
            if any(r['status'] == 'running' and r['lease_until'] >= now for r in daily): reason = 'shared_browser_courier_busy'
            if reason:
                c.rollback()
                return {'blocked': reason}
            request_id = str(uuid.uuid4())
            c.execute('INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?)', (key, brief_hash, project, selection['selected_advisor'], request_id, now, now+p['timeout_seconds']+30, 'running', None, None))
            c.commit()
            return {'request_id': request_id, 'task_key': key}

    def finish(self, task_key, result):
        allowed = {k: result.get(k) for k in ('status', 'reason', 'request_id', 'selected_advisor', 'provider', 'effect', 'elapsed_seconds', 'activity')}
        with self.db() as c:
            c.execute('UPDATE attempts SET status=?,elapsed=?,result_meta=? WHERE task_key=?',
                      (result['status'], result['elapsed_seconds'], json.dumps(allowed), task_key))
            c.commit()


class WrapperTransport:
    def __init__(self, bridge_root, workspace, project, *, runner=None):
        self.root, self.workspace, self.project = _plain(bridge_root), _plain(workspace), project
        if runner is None:
            from .process_runner import run_supervised
            runner = run_supervised
        self.runner = runner

    def get(self, request_id, timeout=15):
        argv = ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                str(self.root/'web-chat.ps1'), '--config', str(self.root/(self.project+'.json')), 'get', request_id]
        done = self.runner(argv, cwd=str(self.workspace), env={**os.environ, 'PYTHONUTF8': '1'}, stdin_text=None, timeout=timeout)
        if len(done.stdout or '') > 100000:
            raise BridgeDirectorError('Oversized local bridge result')
        value = json.loads(done.stdout or '')
        if not isinstance(value, dict):
            raise BridgeDirectorError('Invalid local bridge result')
        return value

    def __call__(self, request, timeout):
        # The wrapper owns the whole handoff window. Leave time for the child's
        # bounded termination/output drain and the broker's durable receipt.
        if type(timeout) is not int or not 60 <= timeout <= 600:
            return {'status':'blocked','reason':'bridge_window_requires_worker_and_finalize_budget'}
        config = _read(self.root/(self.project+'.json'))
        cap = config.get('timeout_seconds', 180)
        if type(cap) is not int or not 30 <= cap <= 600:
            return {'status':'blocked','reason':'invalid_configured_bridge_worker_cap'}
        worker_timeout = min(cap, timeout - 30)
        folder = _plain(self.workspace/'.ai-control'/'inbox'/'bridge-director')
        folder.mkdir(parents=True, exist_ok=True)
        packet = _plain(folder/(request['request_id']+'.txt'))
        text = request['brief']
        with packet.open('x', encoding='utf-8', newline='\n') as stream:
            stream.write(text)
        argv = ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                str(self.root/'web-chat.ps1'), '--config', str(self.root/(self.project+'.json')),
                'ask', '--project', self.project, '--provider', request['provider'],
                '--advisor', request['advisor'], '--request-id', request['request_id'],
                '--worker-timeout-seconds', str(worker_timeout), '--task-file', str(packet)]
        try:
            done = self.runner(argv, cwd=str(self.workspace), env={**os.environ, 'PYTHONUTF8': '1'}, stdin_text=None, timeout=timeout)
            if len(done.stdout or '') > 100000:
                return {'status': 'unknown_effect', 'reason': 'oversized_bridge_transport_result'}
            try:
                value = json.loads(done.stdout or '')
            except ValueError:
                return {'status': 'unknown_effect', 'reason': 'unparseable_bridge_transport_result'}
            if not isinstance(value, dict):
                return {'status': 'unknown_effect', 'reason': 'invalid_bridge_transport_result'}
            return value
        except subprocess.TimeoutExpired:
            return {'status': 'unknown_effect', 'reason': 'bridge_courier_deadline_reached'}
        except Exception:
            return {'status': 'unknown_effect', 'reason': 'bridge_courier_transport_error'}
        finally:
            # Only our exclusively created packet, unchanged, may be removed.
            if packet.exists() and _hash(_plain(packet).read_text(encoding='utf-8')) == _hash(text):
                packet.unlink()


def _validated_result(raw, request, config, elapsed, bridge_root=None):
    base = dict(request_id=request['request_id'], selected_advisor=request['advisor'], provider=request['provider'], elapsed_seconds=round(elapsed, 3))
    if not isinstance(raw, dict) or raw.get('id') not in (None, request['request_id']):
        return _result('unknown_effect', 'uncorrelated_bridge_result', effect='uncertain', **base)
    if (raw.get('id') == request['request_id'] and raw.get('project') == request['project']
            and raw.get('provider') == request['provider']
            and type(raw.get('worker_timeout_seconds')) is int and 1 <= raw['worker_timeout_seconds'] <= 600):
        base['courier_worker_timeout_seconds'] = raw['worker_timeout_seconds']
    # Courier usage measures a local Codex turn, independently of whether the
    # web response/identity can be certified. Keep failed-turn counters only
    # from this exact broker job; anonymous or cross-scope counters stay unknown.
    usage = raw.get('usage')
    correlated = (raw.get('id') == request['request_id']
                  and raw.get('project') == request['project']
                  and raw.get('provider') == request['provider'])
    base['courier_usage'] = ({k: v for k, v in usage.items()
        if k in {'input_tokens', 'cached_input_tokens', 'output_tokens', 'total_tokens'}
        and type(v) is int and 0 <= v <= 100000000} or None) if correlated and isinstance(usage, dict) else None
    status = raw.get('status')
    evidence = raw.get('evidence') or {}
    source = raw.get('source') or {}
    if not isinstance(evidence, dict) or not isinstance(source, dict):
        return _result('unknown_effect', 'invalid_bridge_evidence', effect='uncertain', **base)
    target = config['advisors'][request['advisor']]
    identity = {k: source.get(k) for k in ('provider', 'profile_name', 'extension_instance_id',
        'transport_session_id', 'profile_evidence_sha256', 'account_email', 'workspace_name')}
    transport_proven = _source_transport_valid(raw, config, bridge_root)
    native = config.get('transport') == 'chrome-devtools-mcp'
    observed_sent = evidence.get('send_verified') is True and (not native or transport_proven)
    if status == 'completed':
        answer = raw.get('answer')
        matched = (raw.get('id') == request['request_id'] and raw.get('project') == request['project']
                   and raw.get('provider') == request['provider']
                   and evidence.get('verified') is True and evidence.get('profile_verified') is True
                   and transport_proven
                   and source.get('advisor') == request['advisor']
                   and (not native or observed_sent))
        if request['provider'] == 'chatgpt':
            matched = matched and source.get('account_email') == target['expected_email'] and source.get('workspace_name') == target['workspace_name']
        if not matched or not isinstance(answer, str) or not answer.strip() or len(answer) > 20000:
            return _result('unknown_effect', 'completed_response_identity_or_evidence_unproven', effect='uncertain', **base)
        return _result('ready', 'verified_web_delivery_advice_requires_local_review', effect='sent',
                       advice=answer, actual_identity_evidence=identity,
                       activity={'requests_submitted': 1, 'responses_completed': 1}, **base)
    if status in {'needs_user_auth', 'rate_limited', 'blocked'} and not observed_sent:
        return _result('blocked', status, actual_identity_evidence=identity, **base)
    return _result('pending' if status == 'pending' else 'unknown_effect',
                   'existing_uuid_requires_read_only_recovery_no_resend', effect='sent' if observed_sent else 'uncertain',
                   actual_identity_evidence=identity, activity={'requests_submitted': int(observed_sent), 'responses_completed': 0}, **base)


@_audited_bridge
def run_advice(*, project, task_id, brief, workspace, task_kind='reasoning', complexity='complex',
               mode='build', risk='normal', explicit_brief_authorized=False, policy=None,
               bridge_root=r'C:\AI-Control\web-chat-bridge', shared_store=None, transport=None, clock=None,
               selected_advisor=None):
    """Root integration seam. No provider execution or edits are authorized by advice."""
    if fast_path(mode, complexity, task_kind):
        return _result('skipped', 'fast_path_local')
    if selected_advisor not in ADVISORS:
        return _result('skipped', 'jev_advisor_required_no_programmatic_fallback')
    p = normalize_policy(policy)
    if not p['enabled']:
        return _result('skipped', 'bridge_director_disabled')
    if p['timeout_seconds'] < 60:
        return _result('skipped', 'bridge_window_requires_worker_and_finalize_budget')
    if not valid_project_id(project) or project not in p['authorized_projects']:
        return _result('blocked', 'project_not_authorized')
    if not isinstance(task_id, str) or not _TAG.fullmatch(task_id):
        return _result('blocked', 'invalid_task_identity')
    if p['require_explicit_brief_authorization'] and explicit_brief_authorized is not True:
        return _result('blocked', 'explicit_current_project_brief_not_authorized')
    if not isinstance(brief, str) or not brief.strip() or len(brief.encode('utf-8')) > p['max_prompt_bytes']:
        return _result('skipped', 'compact_brief_required_do_not_silently_truncate')
    if any(ord(c) < 32 and c not in '\n\t\r' for c in brief) or any(pat.search(brief) for pat in _SECRETS):
        return _result('blocked', 'credential_or_control_text_not_sent')
    root = _plain(bridge_root)
    config = _read(root/(project+'.json'))
    if project not in PROJECTS:
        future_root = config.get('workspace_root')
        if not isinstance(future_root, str) or not Path(future_root).is_absolute():
            return _result('blocked', 'future_workspace_not_explicitly_bound')
        if _plain(future_root) != _plain(workspace) or not _plain(future_root).is_dir():
            return _result('blocked', 'future_workspace_binding_mismatch')
    observation_path = root/'runtime'/'web-observations.json'
    observation = _read(observation_path) if observation_path.exists() else {}
    clock = time.time if clock is None else clock
    now = clock()
    store = SharedAdviceStore(shared_store or root.parent/'runtime'/'bridge-director.sqlite')
    prior_reservation = store.lookup(project, task_id, brief)
    if prior_reservation:
        return _existing_result(prior_reservation, project, config, transport or WrapperTransport(root, workspace, project), root)
    selection = plan_advice(project=project, task_kind=task_kind, complexity=complexity, mode=mode,
                            risk=risk, config=config, observations=observation.get('sources', {}),
                            history=store.history(now), policy=p, now=now, transport_state=transport_health(root, now, config=config))
    if selection['status'] != 'selected':
        return selection
    eligible = {item['advisor']: item for item in selection.get('candidates', [])}
    if selected_advisor not in eligible:
        return _result('blocked', 'jev_advisor_not_operational', selected_advisor=selected_advisor)
    selection['shadow_advisor'] = selection['selected_advisor']
    selection['selected_advisor'] = selected_advisor
    selection['provider'] = eligible[selected_advisor]['provider']
    selection['selection_authority'] = 'jev'
    selection['reason'] = 'jev_choice_operationally_validated'
    reservation = store.reserve(project, task_id, brief, selection, p, now)
    if 'blocked' in reservation:
        return _result('blocked', reservation['blocked'])
    if 'existing' in reservation:
        return _existing_result(reservation, project, config, transport or WrapperTransport(root, workspace, project), root)
    request = {'project': project, 'request_id': reservation['request_id'], 'advisor': selection['selected_advisor'],
               'provider': selection['provider'], 'brief': brief}
    transport = transport or WrapperTransport(root, workspace, project)
    begin = clock()
    try:
        raw = transport(request, p['timeout_seconds'])
        result = _validated_result(raw, request, config, max(0, clock()-begin), root)
    except Exception:
        result = _result('unknown_effect', 'transport_failure_preserve_uuid_no_resend', effect='uncertain',
                         request_id=request['request_id'], selected_advisor=request['advisor'], provider=request['provider'],
                         elapsed_seconds=round(max(0, clock()-begin), 3))
    result['selection'] = selection
    try:
        store.finish(reservation['task_key'], result)
    except (sqlite3.Error, OSError):
        # Keep the durable pre-send reservation and the UUID in the returned
        # result. A final receipt write failure cannot justify another send.
        result['accounting_final_receipt'] = 'unavailable_existing_reservation_preserved'
    return result


def _existing_result(reservation, project, config, transport, bridge_root=None):
    prior = reservation['existing']
    if reservation['brief_matches'] and prior['status'] == 'ready' and callable(getattr(transport, 'get', None)):
        request = {'request_id': prior['request_id'], 'advisor': prior['advisor'],
                   'project': project,
                   'provider': 'deepseek' if prior['advisor'] == 'deepseek' else 'chatgpt'}
        try:
            result = _validated_result(transport.get(prior['request_id']), request, config, 0, bridge_root)
            if result['status'] == 'ready':
                result.update(cache_hit=True, activity={'requests_submitted': 0, 'responses_completed': 0})
                return result
        except Exception:
            pass
    return _result('blocked' if not reservation['brief_matches'] else 'existing',
                   'task_packet_changed_no_resend' if not reservation['brief_matches'] else 'existing_uuid_use_local_get_or_read_only_recovery',
                   effect='uncertain' if prior['status'] not in {'ready', 'blocked'} else ('sent' if prior['status'] == 'ready' else 'not_sent'),
                   request_id=prior['request_id'], selected_advisor=prior['advisor'],
                   prior_status=prior['status'], elapsed_seconds=prior['elapsed'] or 0.0)
