"""Pure optional-stage policy; never changes effective risk, quality or routing."""
from __future__ import annotations
import re

_EXPLICIT_ADVICE = re.compile(
    r'^\s*(?:please\s+|por\s+favor\s+)?(?:'
    r'advise\b|give\s+me\s+(?:a\s+)?(?:plan|advice)\b|'
    r'create\s+(?:an?\s+)?(?:implementation\s+)?plan\b|'
    r'dame\s+(?:un\s+)?(?:plan|asesor[ií]a|recomendaci[oó]n)\b|'
    r'(?:elabora|crea|haz)\s+(?:un\s+)?plan\b|'
    r'planifica\b|ases[oó]rame\b)', re.IGNORECASE)


def optional_stage_requirement(packet, *, explicit=False):
    """Authorize optional advice/planning without treating model strength as scope.

    A model can raise the execution quality floor while the task remains a
    bounded normal task. That fact alone does not justify another advisor and
    planner. Unknown complex evidence remains conservative; real risk wins.
    """
    result = lambda allowed, reason: {'allowed': allowed, 'reason': reason}
    if explicit is True:
        return result(True, 'explicit_optional_stage_authorization')
    mode = getattr(packet, 'mode', None)
    route = getattr(packet, 'route', None)
    route = route if isinstance(route, dict) else {}
    classification = route.get('classification')
    classification = classification if isinstance(classification, dict) else {}
    effective = route.get('complexity')
    automatic = classification.get('automatic_complexity')
    requested = route.get('requested_complexity')
    if mode == 'critical' or classification.get('critical_risk_detected') is True:
        return result(True, 'critical_task_risk')
    if automatic in {'complex', 'critical'}:
        return result(True, 'deterministic_complex_task')
    if requested in {'complex', 'critical'}:
        return result(True, 'explicit_complex_task')
    if mode == 'plan':
        return result(True, 'explicit_planning_mode')
    task = getattr(packet, 'task', '')
    if isinstance(task, str) and _EXPLICIT_ADVICE.match(task):
        return result(True, 'explicit_advisory_or_planning_request')
    if effective == 'critical':
        return result(True, 'semantic_critical_task')
    jev = route.get('jev')
    jev = jev if isinstance(jev, dict) else {}
    risk = jev.get('risk_score')
    if type(risk) is int and risk >= 2 and effective in {'complex', 'critical'}:
        return result(True, 'semantic_complex_task_risk')
    if effective == 'complex':
        if (automatic in {'simple', 'normal'} and requested == 'auto'
                and classification.get('critical_risk_detected') is False
                and jev.get('applied') is True
                and jev.get('base_complexity') == automatic
                and jev.get('effective_complexity') == 'complex'
                and type(risk) is int and 0 <= risk < 2
                and jev.get('changes') == ['strong-model escalation ' + jev['base_complexity'] + '->complex']):
            return result(False, 'strong_model_escalation_does_not_authorize_extra_planning')
        return result(True, 'complex_evidence_preserved_conservatively')
    if effective in {'simple', 'normal'}:
        return result(False, 'bounded_task_does_not_require_optional_planning')
    return result(True, 'unknown_task_evidence_preserved_conservatively')
