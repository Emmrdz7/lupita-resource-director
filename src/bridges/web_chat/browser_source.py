"""Reconcile declarative source metadata with an independently checked UI trace."""
from __future__ import annotations

from urllib.parse import urlsplit


CORE_FIELDS = ('provider', 'browser_family', 'browser_id', 'extension_instance_id',
               'tab_id', 'url', 'advisor', 'workspace_name', 'resource_group', 'account_email')


class SourceClaimError(ValueError):
    def __init__(self, fields):
        self.fields = sorted(set(fields))
        super().__init__('Declared source contradicts the observed source: ' + ', '.join(self.fields))


def _origin_matches(url, provider):
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == 'https' and parsed.hostname == {'chatgpt': 'chatgpt.com',
            'deepseek': 'chat.deepseek.com'}.get(provider) and parsed.port in (None, 443)
            and parsed.username is None and parsed.password is None)
    except (TypeError, ValueError, AttributeError):
        return False


def normalize_result_source(result, observed, request, binding):
    """Change only source metadata; the original result validator must still run.

    Missing declarative values are not evidence. A complete, successful trace is
    the authority, and nonempty contradictions in any identity/core field fail.
    """
    unchanged = {'applied': False, 'reason': 'trace_not_complete'}
    if (not isinstance(result, dict) or not isinstance(observed, dict)
            or observed.get('failed_calls') != 0 or observed.get('final_full') is not True):
        return result, unchanged
    source, observations = observed.get('source'), observed.get('observations')
    if (not isinstance(source, dict) or not isinstance(observations, list) or not observations
            or not all(isinstance(row, (list, tuple)) and len(row) == 2
                       and _origin_matches(row[0], request.get('provider')) for row in observations)
            or not _origin_matches(source.get('url'), request.get('provider'))
            or source.get('provider') != 'codex-cua-extension' or source.get('browser_family') != 'chrome'
            or source.get('extension_instance_id') != binding.get('extension_instance_id')
            or source.get('profile_name') not in (None, binding.get('profile_name'))
            or any(not isinstance(source.get(key), str) or not source[key]
                   for key in ('browser_id', 'tab_id', 'extension_instance_id'))
            or request.get('tab_id') is not None and source.get('tab_id') != request['tab_id']):
        return result, unchanged
    target = request.get('target')
    if isinstance(target, dict):
        if source.get('advisor') != request.get('advisor') or source.get('resource_group') != target.get('resource_group'):
            return result, unchanged
        if request.get('provider') == 'chatgpt' and (observed.get('workspace') is None
                or source.get('account_email') != target.get('expected_email')
                or source.get('workspace_name') != target.get('workspace_name')):
            return result, unchanged
    claimed = result.get('source')
    if claimed is None:
        claimed = {}
    if not isinstance(claimed, dict):
        raise SourceClaimError(['source'])
    conflicts = [key for key in CORE_FIELDS if claimed.get(key) not in (None, '')
                 and claimed[key] != source.get(key)]
    profile = claimed.get('profile_name')
    if profile not in (None, '') and profile not in (source.get('profile_name'), binding.get('profile_name')):
        conflicts.append('profile_name')
    if conflicts:
        raise SourceClaimError(conflicts)
    known = set(CORE_FIELDS) | {'profile_name'}
    metadata = {'applied': claimed != source, 'reason': 'authoritative_trace_source',
        'filled_fields': sorted(key for key in known if key in source and claimed.get(key) in (None, '')
                                and claimed.get(key) != source.get(key)),
        'normalized_fields': ['profile_name'] if claimed.get('profile_name') != source.get('profile_name') else [],
        'discarded_extra_field_count': len(set(claimed) - known)}
    return {**result, 'source': dict(source)}, metadata
