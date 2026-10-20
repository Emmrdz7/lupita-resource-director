"""Truthful operational status, without conversation tokens or task content."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


def adoption_status(project):
    """Observations from the current private session, never an execution claim."""
    try:
        from .obsidian_bridge import default_bridge
        from .project_binding import load_binding
        bridge = default_bridge()
        binding = load_binding(bridge.root, bridge.config_path, bridge.settings)
        if binding['id'] != project or bridge._project(project) is None:
            return {'applicable': False, 'loaded_observed': False}
        root = Path(binding['control_root_ref']) / 'projects' / project
        registry_root = Path(binding['integration_contract']['session_registry_root'])
        if registry_root not in {bridge.root, root}:
            raise ValueError('registry_scope')
        session = json.loads((registry_root / 'runtime/remote-control.json').read_text(encoding='utf-8-sig'))['sessions'][project]
        if (session.get('connection_status') == 'stopped' or not session.get('conversation_id')
                or not isinstance(session.get('pid'), int) or session['pid'] <= 0):
            raise ValueError('session_stopped')
        identity = hashlib.sha256(json.dumps([project, session['conversation_id'], session['pid'], session.get('started_utc')]).encode()).hexdigest()
        state = json.loads((root / 'runtime/director-adoption' / (identity + '.json')).read_text(encoding='utf-8'))
        from time import time
        age = time() - float(state.get('updated_at', 0))
        if state.get('project') != project or state.get('memory_namespace') != binding['integration_contract']['memory_namespace'] or not 0 <= age <= 1800:
            raise ValueError('stale_callback')
        return {'applicable': True, 'loaded_observed': bool(state.get('invocations')),
                'invocations_observed': int(state.get('invocations', 0)),
                'native_tool_callbacks_observed': int(state.get('native_tool_callbacks', 0)),
                'memory_context_injections_observed': int(state.get('memory_context_injections', 0)),
                'memory_read_category': state.get('memory_read_category', 'unavailable'),
                'memory_observed_at': state.get('memory_observed_at'),
                'memory_retrieved_at': state.get('memory_retrieved_at'),
                'observation_is_execution_receipt': False}
    except Exception:
        return {'applicable': True, 'loaded_observed': False,
                'reason': 'No current private lifecycle callback observed'}


def safe_jev_status():
    from .jev_router import status, load_config
    raw = status()
    fields = {"enabled", "configured", "mode", "successful_calls", "failed_calls", "shadow_successes",
              "cache_hits", "budget_remaining_hour", "budget_remaining_day", "breaker_open",
              "breaker_retry_after_seconds", "budget_metadata_available", "budget_scope", "budget_kind",
              "shadow_decisions", "applied_decisions", "decision_counters_observed_since",
              "decision_counter_scope", "applied_is_execution_receipt", "quality_or_savings_verified",
              "advice_deltas", "local_call_usage"}
    result = {key: value for key, value in raw.items() if key in fields}
    result["mode"] = raw.get("effective_mode", raw.get("mode", "unknown"))
    config = load_config()
    result["controls"] = {key: config.get(key) for key in (
        "request_total_timeout_seconds", "cache_ttl_seconds", "cache_max_entries",
        "max_calls_per_hour", "max_calls_per_day", "circuit_failure_threshold", "circuit_cooldown_seconds")}
    return result
