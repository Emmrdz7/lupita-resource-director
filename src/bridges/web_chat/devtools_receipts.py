"""Read-only verification of native Bridge files; no browser or provider calls.

These receipts bind broker output to preserved MCP wire evidence. They are not
a signature against an actor who can rewrite both code and local evidence, nor
do transport health records certify a provider account or remaining quota.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from uuid import UUID


PROVIDER = 'chrome-devtools-mcp'
SHA = re.compile(r'[a-f0-9]{64}\Z')
RESULT_FIELDS = ('status', 'id', 'project', 'provider', 'advisor', 'requested_mode',
                 'source', 'evidence', 'answer', 'pending_action', 'resume')


def _plain(value):
    path = Path(value)
    if not path.is_absolute():
        raise ValueError('Absolute evidence paths required')
    for item in (path, *path.parents):
        if item.exists() and (item.is_symlink() or getattr(item.lstat(), 'st_file_attributes', 0) & 0x400):
            raise ValueError('Redirected evidence refused')
    return path


def _json_file(path, limit):
    path = _plain(path)
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError('Evidence absent or too large')
    raw = path.read_bytes()
    if len(raw) > limit:
        raise ValueError('Evidence grew past bound')
    value = json.loads(raw.decode('utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError('Evidence must be an object')
    return value, hashlib.sha256(raw).hexdigest()


def _stamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Evidence timestamp must include timezone')
    return parsed.timestamp()


def _source_matches(raw, config):
    source, native = raw.get('source'), config.get('devtools', {})
    target = config.get('advisors', {}).get(raw.get('advisor'), {})
    if (not isinstance(source, dict) or not isinstance(native, dict)
            or raw.get('advisor') not in {'chatgpt-personal', 'deepseek'}
            or config.get('allowed_projects') != [raw.get('project')]):
        return False
    provider = 'deepseek' if raw['advisor'] == 'deepseek' else 'chatgpt'
    url = urlsplit(source.get('url', ''))
    host = 'chat.deepseek.com' if provider == 'deepseek' else 'chatgpt.com'
    return (raw.get('provider') == provider and source.get('provider') == PROVIDER
            and source.get('browser_family') == 'chrome'
            and source.get('profile_name') == config.get('binding', {}).get('profile_name')
            and isinstance(native.get('session_id'), str) and bool(native['session_id'])
            and source.get('transport_session_id') == native['session_id']
            and SHA.fullmatch(str(native.get('profile_evidence_sha256', ''))) is not None
            and source.get('profile_evidence_sha256') == native['profile_evidence_sha256']
            and source.get('advisor') == raw['advisor']
            and source.get('workspace_name') == target.get('workspace_name')
            and source.get('account_email') == target.get('expected_email')
            and isinstance(source.get('tab_id'), str) and bool(source['tab_id'])
            and url.scheme == 'https' and url.hostname == host and url.port in (None, 443)
            and not url.username and not url.password)


def result_payload(raw):
    value = {key: raw.get(key) for key in RESULT_FIELDS}
    value['evidence'] = dict(value.get('evidence') or {})
    value['evidence'].pop('native_receipt_sha256', None)
    return value


def validate_native_receipt(raw, config, *, bridge_root):
    """Reject labels, missing files, cross-session proof and altered wire data."""
    try:
        if config.get('transport') != PROVIDER or not isinstance(raw, dict) or not _source_matches(raw, config):
            return False
        if raw.get('requested_mode') != 'chat':
            return False
        identifier = raw['id']
        if str(UUID(identifier)) != identifier:
            return False
        root = _plain(bridge_root)
        runtime = _plain(config.get('runtime_dir', str(root / 'runtime/worker')))
        if not runtime.is_relative_to(root / 'runtime'):
            return False
        directory = _plain(runtime / 'devtools-worker')
        diagnostic = raw.get('diagnostics', {}).get('native_transport', {})
        proof = _plain(diagnostic.get('receipt_path', ''))
        if (proof.parent != directory or not re.fullmatch(re.escape(identifier) + r'\.[A-Za-z0-9-]+\.receipts\.json', proof.name)
                or diagnostic.get('transport') != PROVIDER or diagnostic.get('request_id') != identifier
                or diagnostic.get('phase') not in {'send', 'commit', 'observe'}
                or diagnostic.get('session_id') != config['devtools']['session_id']):
            return False
        bundle, digest = _json_file(proof, 32 * 1024 * 1024)
        if (digest != diagnostic.get('receipt_sha256')
                or digest != raw.get('evidence', {}).get('native_receipt_sha256')
                or bundle.get('schema') != 1 or bundle.get('transport') != PROVIDER
                or bundle.get('request_id') != identifier
                or bundle.get('session_id') != config['devtools']['session_id']
                or bundle.get('profile_evidence_sha256') != config['devtools']['profile_evidence_sha256']
                or bundle.get('phase') != diagnostic.get('phase')
                or bundle.get('source') != raw['source']
                or not SHA.fullmatch(str(bundle.get('contract_hash', '')))
                or bundle.get('contract_hash') != raw.get('resume', {}).get('contract_hash')
                or result_payload(bundle.get('result', {})) != result_payload(raw)):
            return False
        records = bundle.get('records')
        if not isinstance(records, list) or not 1 <= len(records) <= 500:
            return False
        snapshots = []
        seen = set()
        for record in records:
            if (not isinstance(record, dict) or record.get('session_id') != bundle['session_id']
                    or record.get('profile_evidence_sha256') != bundle['profile_evidence_sha256']):
                return False
            _stamp(record['observed_at'])
            request = json.loads(record['request_json'])
            response = json.loads(record['response_json'])
            identity = request.get('id')
            if (request.get('jsonrpc') != '2.0' or response.get('jsonrpc') != '2.0'
                    or type(identity) is not int or identity in seen or type(response.get('id')) is not int
                    or response.get('id') != identity
                    or request.get('method') not in {'initialize', 'tools/list', 'tools/call'}
                    or ('result' in response) == ('error' in response)):
                return False
            seen.add(identity)
            if request.get('method') == 'tools/call' and request.get('params', {}).get('name') == 'take_snapshot':
                if str(request.get('params', {}).get('arguments', {}).get('pageId')) != raw['source']['tab_id']:
                    continue
                result = response.get('result', {})
                if isinstance(result, dict) and result.get('isError') is not True:
                    text = '\n'.join(item['text'] for item in result.get('content', [])
                                     if isinstance(item, dict) and item.get('type') == 'text' and isinstance(item.get('text'), str))
                    if 'RootWebArea' in text and raw['source']['url'] in text:
                        snapshots.append(text)
        if not snapshots:
            return False
        if raw.get('status') == 'prepared':
            return any('WEB_CHAT_REQUEST:' + identifier in text for text in snapshots)
        if raw.get('status') == 'completed':
            return any('BEGIN_WEB_CHAT_RESPONSE:' + identifier in text
                       and 'END_WEB_CHAT_RESPONSE:' + identifier in text for text in snapshots)
        if raw.get('evidence', {}).get('send_verified') is True:
            return any(identifier in text for text in snapshots)
        return True
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def read_native_transport_health(config, *, bridge_root, now=None):
    """Read independently written service proof; leave old Work denial intact."""
    unknown = {'status': 'native_transport_unverified', 'fresh': False}
    try:
        if config.get('transport') != PROVIDER:
            return unknown
        root, native = _plain(bridge_root), config.get('devtools', {})
        state = _plain(native.get('state_file', ''))
        if not state.is_relative_to(root / 'runtime'):
            return unknown
        # Never read the service state itself: it contains a DPAPI token.
        path = _plain(state.parent / 'devtools-transport-health.json')
        health, _ = _json_file(path, 8192)
        proof_path = _plain(health.get('proof_path', ''))
        if proof_path.parent != state.parent / 'devtools-health':
            return unknown
        proof, proof_hash = _json_file(proof_path, 32768)
        current = time.time() if now is None else float(now)
        age = current - _stamp(health.get('observed_at'))
        if (health.get('schema') != 1 or health.get('status') not in {'ready', 'unavailable'}
                or health.get('evidence_source') != 'chrome_devtools_mcp_service'
                or health.get('proof_sha256') != proof_hash
                or health.get('session_id') != native.get('session_id')
                or not isinstance(native.get('session_id'), str) or not native['session_id']
                or health.get('profile_evidence_sha256') != native.get('profile_evidence_sha256')
                or not SHA.fullmatch(str(native.get('profile_evidence_sha256', '')))
                or health.get('profile_name') != config.get('binding', {}).get('profile_name')
                or proof.get('schema') != 1 or proof.get('transport') != PROVIDER
                or proof.get('evidence_source') != health['evidence_source']
                or proof.get('session_id') != health['session_id']
                or proof.get('observed_at') != health['observed_at']
                or proof.get('profile_evidence_sha256') != health['profile_evidence_sha256']
                or proof.get('profile_name') != health['profile_name'] or age < 0):
            return unknown
        protocol = proof.get('last_protocol_receipt')
        if (not isinstance(protocol, dict) or protocol.get('transport') != PROVIDER
                or protocol.get('session_id') != health['session_id']
                or protocol.get('profile_evidence_sha256') != health['profile_evidence_sha256']
                or protocol.get('method') != 'tools/call' or protocol.get('rpc_error') is not False
                or protocol.get('tool_error') is not False
                or protocol.get('tool') not in {'list_pages', 'take_snapshot', 'click', 'fill', 'type_text', 'press_key', 'evaluate_script'}
                or not SHA.fullmatch(str(protocol.get('request_sha256', '')))
                or not SHA.fullmatch(str(protocol.get('response_sha256', '')))
                or current - _stamp(protocol.get('observed_at')) < 0):
            return unknown
        ready = (health['status'] == 'ready' and proof.get('running') is True
                 and isinstance(proof.get('approved_page_ids'), list)
                 and all(type(value) is int and value >= 0 for value in proof['approved_page_ids'])
                 and len(set(proof['approved_page_ids'])) >= 2)
        return {'schema': 1, 'status': 'ready' if ready else 'native_transport_unavailable',
                'fresh': age <= 900, 'observed_at': health['observed_at'],
                'evidence_source': health['evidence_source'], 'proof_sha256': proof_hash,
                'transport': PROVIDER, 'session_id': health['session_id']}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return unknown
