"""Evidence and actual usage of a web courier, distinct from local task success."""
from __future__ import annotations

import hashlib
import math
import re
from typing import Any

from .config import ConfigError, control_root, load_json, save_json
from .locks import project_writer_lock
from .master_bridge import ADVISORS, EXPECTED_EMAILS, _regular
from .master_telemetry import record


def verified_delivery(result: Any, request_id: str, advisor: str, target: dict | None = None) -> bool:
    """Accept only the exact completed request and validated browser receipt."""
    if not isinstance(result, dict) or advisor not in ADVISORS:
        return False
    provider = 'deepseek' if advisor == 'deepseek' else 'chatgpt'
    if any(result.get(key) != value for key, value in (
            ('id', request_id), ('project', 'lupita'), ('provider', provider),
            ('advisor', advisor), ('status', 'completed'))):
        return False
    evidence, source = result.get('evidence'), result.get('source')
    if not isinstance(evidence, dict) or not isinstance(source, dict):
        return False
    if (source.get('advisor') != advisor or evidence.get('advisor', advisor) != advisor
            or any(evidence.get(key) is not True for key in ('verified', 'profile_verified', 'response_envelope_verified'))
            or evidence.get('generation_active') is not False):
        return False
    if provider == 'chatgpt':
        expected_workspace = target.get('workspace_name') if isinstance(target, dict) else None
        if (not expected_workspace or source.get('workspace_name') != expected_workspace
                or source.get('account_email') != EXPECTED_EMAILS[advisor]
                or evidence.get('account_verified') is not True or evidence.get('workspace_verified') is not True):
            return False
    return isinstance(result.get('answer'), str) and bool(result['answer'].strip())


def _reported_usage(result: dict) -> dict:
    raw = result.get('usage')
    if not isinstance(raw, dict):
        return {}
    tokens = {key: raw[key] for key in ('input_tokens', 'output_tokens', 'cached_input_tokens', 'total_tokens')
              if type(raw.get(key)) is int and raw[key] >= 0}
    usage: dict[str, Any] = {'tokens': tokens} if tokens else {}
    for key in ('reported_cost_usd', 'cost_usd', 'charged_usd'):
        amount = raw.get(key)
        if type(amount) in (int, float) and math.isfinite(amount) and amount >= 0:
            usage['reported_cost_usd'] = amount
            break
    return usage


def record_courier_outcome(selected: dict, *, advisor: str, request_id: str,
                           result: dict | None, duration_seconds: float,
                           target: dict | None = None, error_type: str | None = None,
                           operation: str = 'send_advice') -> dict:
    """Record one selection's courier result, without estimating absent usage.

    The operation exit code describes delivery only. Local code/task completion
    remains explicitly unverified; a browser reply is not evidence of that work.
    """
    decision_id = selected.get('jev_decision_id')
    if (not isinstance(decision_id, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,96}', decision_id)
            or not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,96}', request_id)
            or advisor not in ADVISORS or operation not in {'send_advice', 'read_only_recovery'}
            or type(duration_seconds) not in (int, float)
            or not math.isfinite(duration_seconds) or duration_seconds < 0):
        raise ConfigError('Invalid courier outcome identity or duration')
    output = result if isinstance(result, dict) else {}
    verified = verified_delivery(output, request_id, advisor, target)
    if operation == 'read_only_recovery':
        evidence = output.get('evidence') if isinstance(output.get('evidence'), dict) else {}
        verified = (verified and output.get('provenance') == 'verified_read_only_courier_recovery'
                    and evidence.get('read_only_recovery') is True and evidence.get('request_visible') is True
                    and evidence.get('submitted') is not True and evidence.get('send_verified') is not True)
    status = output.get('status')
    status = status if status in {'completed', 'blocked', 'needs_user_auth', 'rate_limited', 'pending', 'unknown_effect'} else 'unknown_effect'
    usage = _reported_usage(output)
    answer = output.get('answer')
    receipt = {'schema': 1, 'scope': 'bridge_delivery', 'decision_id': decision_id, 'operation': operation,
        'request_id': request_id, 'advisor': advisor, 'status': status, 'delivery_verified': verified,
        'local_task_verified': False, 'duration_seconds': duration_seconds,
        'usage': usage, 'usage_reported': bool(usage),
        'completion_status': 'courier_delivery_verified' if verified else 'courier_unverified',
        'operation_exit_code': 0 if verified else 2,
        'answer_sha256': hashlib.sha256(answer.encode()).hexdigest() if isinstance(answer, str) else None}
    if operation == 'read_only_recovery' and output.get('provenance') == 'verified_read_only_courier_recovery':
        receipt['provenance'] = output['provenance']
    if error_type and isinstance(error_type, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,79}', error_type):
        receipt['error_type'] = error_type
    path = _regular(control_root() / 'runtime/courier-outcomes' / (decision_id + '.json'))
    with project_writer_lock('courier-outcome'):
        if path.exists():
            stored = load_json(path)
            if (stored.get('request_id') != request_id or stored.get('advisor') != advisor
                    or stored.get('operation', 'send_advice') != operation):
                raise ConfigError('Courier decision already belongs to another request')
            receipt = stored  # Re-delivery keeps the original measured duration and usage.
        else:
            save_json(path, receipt)
        from .jev_director import record_outcome
        record_outcome(decision_id, exit_code=receipt['operation_exit_code'],
            duration_seconds=receipt['duration_seconds'], usage=receipt['usage'],
            verification='not_independently_verified', verification_evidence=str(path.resolve()),
            request_id=request_id, completion_status=receipt['completion_status'])
    tokens = receipt['usage'].get('tokens', {})
    record('bridge', 'courier_outcome', correlation_id=request_id, request_id=request_id,
           decision_id=decision_id, advisor=advisor, pool=selected.get('pool'),
           model=selected.get('model'), status=receipt['completion_status'],
           confirmed=receipt['delivery_verified'], verification='local_task_not_verified',
           duration_ms=round(receipt['duration_seconds'] * 1000),
           input_tokens=tokens.get('input_tokens'), output_tokens=tokens.get('output_tokens'),
           cost_usd=receipt['usage'].get('reported_cost_usd'))
    return receipt
