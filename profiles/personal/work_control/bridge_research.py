"""Project-scoped durable research selected by Jev; existing broker owns sends.

The original UUID survives every phase. Research can outlive a CLI invocation;
collect observes it without sending another prompt. Full reports are artifacts,
not verified instructions or a substitute for local acceptance checks.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import time

from .bridge_director import (SharedAdviceStore, _audited_bridge, _plain, _read,
                             _result, _TAG, _SECRETS, _source_transport_valid,
                             normalize_policy, plan_advice, transport_health, advisory_modes)


class ResearchTransport:
    def __init__(self, root, workspace, project, runner=None):
        self.root, self.workspace, self.project = _plain(root), _plain(workspace), project
        if runner is None:
            from .process_runner import run_supervised
            runner = run_supervised
        self.runner = runner

    def call(self, action, *, request_id=None, packet=None, preparation_sha256=None,
             plan_sha256=None, include_report=False, timeout=210):
        import os
        argv = ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                str(self.root / 'web-research.ps1'), '--config',
                str(self.root / (self.project + '.json')), action]
        if action == 'submit':
            argv += ['--packet', str(packet)]
        else:
            argv.append(str(request_id))
        if preparation_sha256:
            argv += ['--preparation-sha256', preparation_sha256]
        if plan_sha256:
            argv += ['--plan-sha256', plan_sha256]
        if include_report and action == 'get':
            argv += ['--include-report']
        done = self.runner(argv, cwd=str(self.workspace), env={**os.environ, 'PYTHONUTF8': '1'},
                           stdin_text=None, timeout=timeout)
        if len(done.stdout or '') > 1000000:
            raise ValueError('research_receipt_too_large')
        value = json.loads(done.stdout or '{}')
        if done.returncode != 0 or not isinstance(value, dict) or value.get('error'):
            raise ValueError('research_broker_failed')
        return value


def _context_builder(root):
    manifest = _read(_plain(root / 'manifest.json'))
    expected = next((r['sha256'] for r in manifest.get('files', [])
                     if r.get('path') == 'research_context.py'), None)
    path = _plain(root / 'research_context.py')
    if not expected or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError('research_context_integrity_failed')
    spec = importlib.util.spec_from_file_location('_verified_research_context', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_dossier


def _receipt(raw, project, advisor, identity, config, bridge_root=None):
    base = dict(request_id=identity, selected_advisor=advisor,
                provider='deepseek' if advisor == 'deepseek' else 'chatgpt', workflow='durable_research')
    if (not isinstance(raw, dict) or raw.get('id') != identity or raw.get('project') != project or raw.get('advisor') != advisor
            or raw.get('provider') != base['provider']):
        return _result('unknown_effect', 'research_receipt_scope_mismatch', effect='uncertain', **base)
    evidence, source = raw.get('evidence') or {}, raw.get('source') or {}
    if not isinstance(evidence, dict) or not isinstance(source, dict):
        return _result('unknown_effect', 'research_evidence_invalid', effect='uncertain', **base)
    transport_proven = _source_transport_valid(raw, config, bridge_root)
    sent = evidence.get('send_verified') is True and (
        config.get('transport') != 'chrome-devtools-mcp' or transport_proven)
    status = raw.get('status')
    if status == 'completed':
        target = config['advisors'][advisor]
        valid = (evidence.get('verified') is True and evidence.get('context_match') is True
                 and evidence.get('profile_verified') is True and evidence.get('mode_verified') is True
                 and transport_proven and source.get('advisor') == advisor
                 and (config.get('transport') != 'chrome-devtools-mcp' or sent)
                 and evidence.get('request_id') == identity
                 and evidence.get('requested_mode') == raw.get('requested_mode')
                 and source.get('workspace_name') == target.get('workspace_name'))
        if advisor == 'chatgpt-personal':
            valid = valid and evidence.get('account_verified') is True and source.get('account_email') == target['expected_email']
        answer = raw.get('answer')
        if not valid or not isinstance(answer, str) or not answer.strip() or len(answer) > 200000:
            return _result('unknown_effect', 'research_completion_not_proven', effect='uncertain', **base)
        return _result('ready', 'research_delivery_verified_requires_local_review', effect='sent',
                       advice=answer, report_sha256=hashlib.sha256(answer.encode()).hexdigest(),
                       actual_web_model=source.get('model'), requested_mode=raw.get('requested_mode'),
                       activity={'requests_submitted': 1, 'responses_completed': 1}, **base)
    if status in {'blocked', 'needs_user_auth', 'rate_limited', 'context_mismatch', 'partial_submission'}:
        return _result('blocked', 'research_' + status, effect='sent' if sent else 'not_sent', **base)
    return _result('pending' if status in {'queued', 'prepared', 'running', 'pending', 'action_required'} else 'unknown_effect',
                   'research_' + str(status), effect='sent' if sent else 'uncertain',
                   broker_status=status, pending_action=raw.get('pending_action'),
                   activity={'requests_submitted': int(sent), 'responses_completed': 0}, **base)


def _scoped(raw, project, advisor, identity):
    return (isinstance(raw, dict) and raw.get('id') == identity and raw.get('project') == project
            and raw.get('advisor') == advisor
            and raw.get('provider') == ('deepseek' if advisor == 'deepseek' else 'chatgpt'))


def _commit_hash(raw, project, advisor, identity, config, bridge_root=None):
    """A broker preparation is not a send permit without its exact scope/evidence."""
    if not _scoped(raw, project, advisor, identity) or raw.get('status') != 'prepared':
        return None
    action, evidence, source = (raw.get(key) for key in ('pending_action', 'evidence', 'source'))
    if not all(isinstance(value, dict) for value in (action, evidence, source)):
        return None
    digest = action.get('preparation_sha256')
    target = config['advisors'][advisor]
    if (action.get('kind') != 'commit_prepared_request' or not isinstance(digest, str)
            or not re.fullmatch('[a-f0-9]{64}', digest)
            or evidence.get('prepared') is not True or evidence.get('preparation_verified') is not True
            or evidence.get('context_match') is not True or evidence.get('send_verified') is not False
            or evidence.get('request_id') != identity or evidence.get('requested_mode') != raw.get('requested_mode')
            or raw.get('requested_mode') not in advisory_modes(config,advisor) or evidence.get('profile_verified') is not True
            or evidence.get('mode_verified') is not True or source.get('advisor') != advisor
            or not _source_transport_valid(raw, config, bridge_root)
            or source.get('workspace_name') != target.get('workspace_name')
            or (advisor == 'chatgpt-personal' and (evidence.get('account_verified') is not True
                or source.get('account_email') != target.get('expected_email')))):
        return None
    return digest


def _archive_memory(project, identity, archive, workspace):
    """Persist artifact provenance only; research claims remain unreviewed."""
    try:
        expected = _plain(Path(workspace) / '.ai-control/research' / identity / 'report.md')
        record = archive.get('files', {}).get('report.md', {})
        if (not expected.is_file() or _plain(record.get('path', '')) != expected
                or hashlib.sha256(expected.read_bytes()).hexdigest() != record.get('sha256')):
            return {'queued': False, 'category': 'research_archive_not_verified'}
        from .obsidian_bridge import default_bridge
        bridge = default_bridge()
        if bridge.settings.get('automatic_persistence', True) is not True:
            return {'queued': False, 'category': 'automatic_persistence_disabled'}
        event = 'research-' + identity
        queued = bridge.enqueue(project, 'knowledge', {
            'topic': 'CLI research ' + identity,
            'knowledge': ('A web research report was delivered and archived for this project. '
                          'Its factual claims have not been independently reviewed or accepted. '
                          'Request: ' + identity + '. Artifact: ' + str(expected)
                          + '. SHA256: ' + record['sha256'] + '. Read and validate before relying on it.')},
            event_id=event, approved=True, verified=False)
        scheduled = bridge.schedule_delivery(project, event_id=event) if queued.get('queued') else {}
        return {**queued, 'scheduled': bool(scheduled.get('scheduled'))}
    except Exception:
        return {'queued': False, 'category': 'research_archive_memory_unavailable'}


@_audited_bridge
def run_research_advice(*, project, task_id, brief, workspace, selected_advisor, policy,
                        bridge_root, requested_mode='chat', shared_store=None, transport=None, context_builder=None):
    p = normalize_policy(policy)
    if not p['enabled'] or project not in p['authorized_projects']:
        return _result('blocked', 'research_project_not_authorized')
    if p['require_explicit_brief_authorization']:
        return _result('blocked', 'standing_research_policy_not_authorized')
    if (not isinstance(task_id, str) or not _TAG.fullmatch(task_id) or not isinstance(brief, str)
            or not brief.strip() or len(brief.encode()) > p['max_prompt_bytes']
            or any(ord(char) < 32 and char not in '\r\n\t' for char in brief)
            or any(pattern.search(brief) for pattern in _SECRETS)):
        return _result('blocked', 'invalid_research_brief')
    root, workspace = _plain(bridge_root), _plain(workspace)
    config = _read(root / (project + '.json'))
    if requested_mode not in advisory_modes(config,selected_advisor):
        return _result('blocked','requested_research_mode_unavailable',requested_mode=requested_mode)
    binding = config.get('research', {}).get('project_bindings', {}).get(project, {})
    if (config.get('allowed_projects') != [project] or config.get('research', {}).get('enabled') is not True
            or not binding.get('project_root') or _plain(binding['project_root']) != workspace):
        return _result('blocked', 'research_scope_not_bound')
    store = SharedAdviceStore(shared_store or root.parent / 'runtime/bridge-director.sqlite')
    courier = transport or ResearchTransport(root, workspace, project)
    # Preserve historical chat task hashes while binding new advanced-mode
    # requests to the requested mode as well as the complete authorized brief.
    reservation_brief = brief if requested_mode == 'chat' else '\0mode:' + requested_mode + '\0' + brief
    prior = store.lookup(project, task_id, reservation_brief)
    if prior:
        if not prior['brief_matches']:
            return _result('blocked', 'task_packet_changed_no_resend', request_id=prior['existing']['request_id'])
        identity = prior['existing']['request_id']
        advisor = prior['existing']['advisor']
        try:
            result = _receipt(courier.call('get', request_id=identity, include_report=True, timeout=15),
                              project, advisor, identity, config, root)
            result['activity'] = {'requests_submitted': 0, 'responses_completed': 0}
            result['cache_hit'] = True
            store.finish(prior['existing']['task_key'], result)
            return result
        except Exception:
            return _result('unknown_effect', 'existing_research_uuid_preserved', effect='uncertain', request_id=identity)
    plan = plan_advice(project=project, task_kind='research', complexity='complex', mode='plan',
                       config=config, history=store.history(time.time()), policy=p,
                       transport_state=transport_health(root, config=config))
    if plan.get('reason') in {'browser_access_disabled', 'browser_access_revalidation_required', 'native_transport_not_verified'}:
        return _result('blocked', plan['reason'], selected_advisor=selected_advisor)
    if selected_advisor not in {'chatgpt-personal', 'deepseek'} or selected_advisor not in {
            row['advisor'] for row in plan.get('candidates', [])}:
        return _result('blocked', 'jev_research_advisor_unavailable')
    plan['selected_advisor'] = selected_advisor
    plan['provider'] = config['advisors'][selected_advisor]['provider']
    reservation = store.reserve(project, task_id, reservation_brief, plan, p, time.time())
    if 'request_id' not in reservation:
        return _result('blocked', reservation.get('blocked', 'research_reservation_exists'))
    identity, start = reservation['request_id'], time.monotonic()
    attempted = False
    def call(action, **kwargs):
        remaining = p['timeout_seconds'] - (time.monotonic() - start)
        if remaining < 1:
            raise TimeoutError('research_foreground_budget_exhausted')
        kwargs['timeout'] = min(kwargs.get('timeout', 15), remaining)
        return courier.call(action, **kwargs)
    try:
        builder = context_builder or _context_builder(root)
        target = config['advisors'][selected_advisor]
        dossier = builder(project=project, memory_namespace=binding['memory_namespace'],
            project_root=str(workspace), request_id=identity,
            objective='Research and analyse the attached authorized project brief; distinguish evidence and uncertainty.',
            sources=[{'project': project, 'id': 'authorized-brief', 'kind': 'request_context',
                      'locator': 'authorized-brief', 'text': brief,
                      'selection_reason': 'Bounded task and context selected by the owning project CLI.'}],
            created_utc=datetime.now(timezone.utc).isoformat(),
            constraints=['Advisory report only; local executor verifies and applies changes.',
                         'Use public sources if needed; no private connectors, communications, purchases or account changes.'],
            destination={'provider': target['provider'], 'account_route': selected_advisor,
                         'workspace': target.get('workspace_name')},
            authorization={'authorized': True, 'basis': 'project_policy', 'reference': 'Jev Bridge project policy 2026-11-02'},
            confidentiality='project_internal')
        phase_cap = min(180, max(60, (p['timeout_seconds'] - 30) // 2))
        packet = {'dossier': dossier, 'advisor': selected_advisor, 'requested_mode': requested_mode,
                  'timeout_seconds': phase_cap, 'deep_think': True}
        folder = _plain(workspace / '.ai-control/inbox/bridge-research')
        folder.mkdir(parents=True, exist_ok=True)
        packet_path = folder / (identity + '.json')
        with packet_path.open('x', encoding='utf-8') as handle:
            json.dump(packet, handle, ensure_ascii=False, indent=2)
        submitted = call('submit', packet=packet_path, timeout=15)
        if not _scoped(submitted, project, selected_advisor, identity) or submitted.get('status') != 'queued':
            raise ValueError('research_submit_scope_mismatch')
        attempted = True
        raw = call('send', request_id=identity, timeout=phase_cap + 15)
        if not _scoped(raw, project, selected_advisor, identity):
            raise ValueError('research_send_scope_mismatch')
        preparation = _commit_hash(raw, project, selected_advisor, identity, config, root)
        if preparation and p['timeout_seconds'] - (time.monotonic() - start) >= phase_cap + 15:
            raw = call('commit', request_id=identity,
                       preparation_sha256=preparation, timeout=phase_cap + 15)
        if raw.get('status') == 'completed':
            raw = call('get', request_id=identity, include_report=True, timeout=15)
        result = _receipt(raw, project, selected_advisor, identity, config, root)
        if result['status'] == 'ready':
            try:
                result['archive'] = call('archive', request_id=identity, timeout=15)
                result['memory'] = _archive_memory(project, identity, result['archive'], workspace)
            except Exception:
                result['archive_warning'] = 'verified_report_available_archive_pending'
    except Exception as exc:
        result = _result('unknown_effect' if attempted else 'blocked', 'research_phase_failed_preserve_uuid',
                         effect='uncertain' if attempted else 'not_sent', request_id=identity,
                         selected_advisor=selected_advisor, error_type=type(exc).__name__)
    result['elapsed_seconds'] = round(time.monotonic() - start, 3)
    result['workflow'] = 'durable_research'
    result['requested_mode'] = requested_mode
    try:
        store.finish(reservation['task_key'], result)
    except Exception:
        result['accounting_final_receipt'] = 'unavailable_existing_reservation_preserved'
    return result


def main_action(args):
    from .config import control_root, normalize_project, project_root
    project = normalize_project(args.project)
    root, workspace = control_root() / 'web-chat-bridge', project_root(project)
    action = args.action
    if action not in {'submit', 'send', 'commit', 'confirm-plan', 'collect', 'get', 'archive'}:
        raise ValueError('unknown_research_action')
    if action in {'send', 'commit', 'confirm-plan', 'collect'}:
        client = _read(root / (project + '.json'))
        health = transport_health(root, config=client)
        if client.get('transport') == 'chrome-devtools-mcp' and (
                health.get('status') != 'ready' or health.get('fresh') is not True):
            return _result('blocked', 'native_transport_not_verified',
                           request_id=getattr(args, 'request_id', None),
                           workflow='durable_research', transport_observed_at=health.get('observed_at'))
        if health.get('status') == 'browser_access_disabled':
            return _result('blocked', 'browser_access_disabled' if health.get('fresh')
                           else 'browser_access_revalidation_required',
                           request_id=getattr(args, 'request_id', None),
                           workflow='durable_research', transport_observed_at=health.get('observed_at'))
    transport = ResearchTransport(root, workspace, project)
    identity = getattr(args, 'request_id', None)
    packet = getattr(args, 'packet', None)
    if action == 'submit':
        if packet is None or not _plain(packet).is_relative_to(_plain(workspace)):
            raise ValueError('research_packet_outside_project')
        value = _read(packet)
        manifest = value.get('dossier', {}).get('manifest', {})
        if manifest.get('project') != project or value.get('advisor') not in {'chatgpt-personal', 'deepseek'}:
            raise ValueError('research_packet_scope_mismatch')
    else:
        try:
            import uuid
            if str(uuid.UUID(identity)) != identity:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ValueError('research_uuid_required') from None
        existing = transport.call('get', request_id=identity, include_report=bool(getattr(args, 'include_report', False)), timeout=15)
        advisor = existing.get('advisor')
        if advisor not in {'chatgpt-personal', 'deepseek'} or not _scoped(existing, project, advisor, identity):
            raise ValueError('research_request_scope_mismatch')
        if action == 'get':
            return existing
        if action == 'commit':
            expected = existing.get('pending_action', {}).get('preparation_sha256')
            if (existing.get('status') != 'prepared' or not isinstance(expected, str)
                    or not re.fullmatch('[a-f0-9]{64}', expected)
                    or getattr(args, 'preparation_sha256', None) != expected):
                raise ValueError('research_preparation_mismatch')
        if action == 'confirm-plan':
            pending = existing.get('pending_action', {})
            expected = pending.get('plan_sha256')
            if (existing.get('status') != 'action_required' or existing.get('requested_mode') != 'deep-research'
                    or pending.get('kind') != 'confirm_research_plan' or not isinstance(expected,str)
                    or not re.fullmatch('[a-f0-9]{64}',expected) or getattr(args,'plan_sha256',None) != expected
                    or not _source_transport_valid(existing,client,root)):
                raise ValueError('research_plan_mismatch')
    result = transport.call(action, request_id=getattr(args, 'request_id', None),
                            packet=getattr(args, 'packet', None),
                            preparation_sha256=getattr(args, 'preparation_sha256', None),
                            plan_sha256=getattr(args, 'plan_sha256', None),
                            include_report=getattr(args, 'include_report', False))
    if action == 'archive':
        result['memory'] = _archive_memory(project, identity, result, workspace)
    elif action != 'submit' and not _scoped(result, project, advisor, identity):
        raise ValueError('research_result_scope_mismatch')
    elif action == 'collect' and result.get('status') == 'completed':
        complete = transport.call('get', request_id=identity, include_report=True, timeout=15)
        config = _read(root/(project+'.json'))
        validated = _receipt(complete, project, advisor, identity, config, root)
        if validated['status'] != 'ready':
            return validated
        try:
            result['archive'] = transport.call('archive', request_id=identity, timeout=15)
            result['memory'] = _archive_memory(project, identity, result['archive'], workspace)
        except Exception:
            result['archive_warning'] = 'verified_report_available_archive_pending'
        try:
            from .jev_director import record_advisory_collection
            result['jev_feedback_recorded'] = record_advisory_collection(project, validated)
        except Exception:
            result['jev_feedback_recorded'] = False
        if getattr(args, 'include_report', False):
            result['answer'] = complete['answer']
    return result
