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
    stable = native.get('profile_binding_id')
    session = source.get('transport_session_id')
    if stable:
        if (str(UUID(stable)) != stable or source.get('profile_binding_id') != stable
                or not isinstance(session, str) or str(UUID(session)) != session):
            return False
    elif (not isinstance(native.get('session_id'), str) or not native['session_id']
          or session != native['session_id']):
        return False
    return (raw.get('provider') == provider and source.get('provider') == PROVIDER
            and source.get('browser_family') == 'chrome'
            and source.get('profile_name') == config.get('binding', {}).get('profile_name')
            and SHA.fullmatch(str(native.get('profile_evidence_sha256', ''))) is not None
            and source.get('profile_evidence_sha256') == native['profile_evidence_sha256']
            and source.get('advisor') == raw['advisor']
            and source.get('workspace_name') == target.get('workspace_name')
            and source.get('account_email') == target.get('expected_email')
            and isinstance(source.get('tab_id'), str) and bool(source['tab_id'])
            and url.scheme == 'https' and url.hostname == host and url.port in (None, 443)
            and not url.username and not url.password)


def _binding_proof_valid(claim, native, *, session, provider, page_id, source_url=None):
    """Verify the exact owned-marker RPC, not a matching config/status label."""
    # Keep this sealed verifier self-contained: private CLI consumers load this
    # file by hash without trusting a mutable global module search path.
    key = '__lupita_profile_binding_v1'
    read_function = '() => ({marker:window.localStorage.getItem("__lupita_profile_binding_v1"),url:window.location.href})'
    if not isinstance(claim, dict) or not isinstance(native, dict):
        return False
    binding = native.get('profile_binding_id')
    marker_hash = native.get('profile_marker_sha256')
    if (not isinstance(binding, str) or str(UUID(binding)) != binding
            or not isinstance(session, str) or str(UUID(session)) != session
            or not SHA.fullmatch(str(marker_hash))
            or claim.get('binding_id') != binding or claim.get('marker_sha256') != marker_hash
            or claim.get('session_id') != session or type(page_id) is not int or page_id < 0
            or claim.get('page_id') != page_id
            or claim.get('evidence_source') != 'lupita_owned_profile_marker'):
        return False
    url = urlsplit(claim.get('url', ''))
    host = {'chatgpt': 'chatgpt.com', 'deepseek': 'chat.deepseek.com'}.get(provider)
    if (not host or url.scheme != 'https' or url.hostname != host or url.port not in (None, 443)
            or url.username or url.password or url.fragment):
        return False
    if source_url:
        final = urlsplit(source_url)
        if (final.scheme != url.scheme or final.hostname != url.hostname
                or final.port not in (None, 443) or final.username or final.password):
            return False
    wire, metadata = claim.get('protocol_receipt'), claim.get('receipt')
    if (not isinstance(wire, dict) or not isinstance(metadata, dict)
            or wire.get('session_id') != session
            or wire.get('profile_evidence_sha256') != native.get('profile_evidence_sha256')):
        return False
    request, response = json.loads(wire['request_json']), json.loads(wire['response_json'])
    request_id = request.get('id')
    args = request.get('params', {}).get('arguments', {})
    result = response.get('result')
    if (request.get('jsonrpc') != '2.0' or response.get('jsonrpc') != '2.0'
            or type(request_id) is not int or type(response.get('id')) is not int
            or response.get('id') != request_id or request.get('method') != 'tools/call'
            or request.get('params', {}).get('name') != 'evaluate_script'
            or not isinstance(args, dict) or set(args) != {'pageId', 'function'}
            or args['pageId'] != page_id or type(args['pageId']) is not int
            or 'error' in response or not isinstance(result, dict) or result.get('isError') is True):
        return False
    text = '\n'.join(row['text'] for row in result.get('content', [])
                     if isinstance(row, dict) and row.get('type') == 'text' and isinstance(row.get('text'), str))
    blocks = re.findall(r'```(?:json)?\s*([\s\S]*?)\s*```', text)
    values = []
    for item in blocks if blocks else [text.strip()]:
        try:
            values.append(json.loads(item))
        except ValueError:
            continue
    if len(values) != 1:
        return False
    value = values[0]
    if not isinstance(value, dict) or value.get('url') != claim['url']:
        return False
    marker_text = value.get('marker') if args['function'] == read_function else value.get('value')
    if not isinstance(marker_text, str) or len(marker_text) > 2048:
        return False
    marker = json.loads(marker_text)
    if (not isinstance(marker, dict) or set(marker) != {'schema', 'binding_id', 'profile_id'}
            or type(marker['schema']) is not int or marker['schema'] != 1
            or marker['binding_id'] != binding or not SHA.fullmatch(str(marker['profile_id']))
            or json.dumps(marker, ensure_ascii=True, sort_keys=True, separators=(',', ':')) != marker_text
            or hashlib.sha256(marker_text.encode()).hexdigest() != marker_hash):
        return False
    install_function = ('() => { const key="' + key + '"; const expected=' + json.dumps(marker_text, ensure_ascii=True) + '; '
        'const found=window.localStorage.getItem(key); '
        'if(found!==null && found!==expected) return {status:"conflict"}; '
        'if(found===null) window.localStorage.setItem(key,expected); '
        'return {status:"installed",value:window.localStorage.getItem(key),url:window.location.href}; }')
    if args['function'] != read_function and not (args['function'] == install_function and value.get('status') == 'installed'):
        return False
    observed = _stamp(wire['observed_at'])
    return (observed <= time.time() + 5 and metadata.get('transport') == PROVIDER
            and metadata.get('session_id') == session and metadata.get('rpc_id') == request_id
            and metadata.get('method') == 'tools/call' and metadata.get('tool') == 'evaluate_script'
            and metadata.get('profile_evidence_sha256') == wire['profile_evidence_sha256']
            and metadata.get('observed_at') == wire['observed_at']
            and metadata.get('request_sha256') == hashlib.sha256(wire['request_json'].encode()).hexdigest()
            and metadata.get('response_sha256') == hashlib.sha256(wire['response_json'].encode()).hexdigest()
            and metadata.get('rpc_error') is False and metadata.get('tool_error') is False)


def result_payload(raw):
    value = {key: raw.get(key) for key in RESULT_FIELDS}
    value['evidence'] = dict(value.get('evidence') or {})
    value['evidence'].pop('native_receipt_sha256', None)
    return value


def _mode_selection_valid(raw, snapshots):
    mode = raw.get('requested_mode')
    if mode == 'chat':
        return True
    evidence = raw.get('evidence', {})
    selection = evidence.get('mode_selection', {})
    if (raw.get('provider') != 'chatgpt' or mode not in {'pro', 'deep-research'}
            or evidence.get('selected_mode') != mode or selection.get('mode') != mode):
        return False
    for body in snapshots:
        if hashlib.sha256(body.encode('utf-8')).hexdigest() != selection.get('observation_sha256'):
            continue
        if mode == 'pro':
            return (selection.get('kind') == 'native_power_menu' and selection.get('label') == 'Pro'
                    and selection.get('value') == 5 and bool(re.search(
                        r'menuitem "Potencia" description="Pro, 5 de 5\. Usa las teclas de flecha izquierda y derecha para ajustar la potencia\."[^\n]*keyshortcuts="ArrowLeft ArrowRight"', body)))
        return (selection.get('kind') == 'native_research_chip' and selection.get('label') == 'Investigación avanzada'
                and 'WEB_CHAT_REQUEST:' + raw['id'] in body and bool(re.search(
                    r'image "Investigación avanzada" url="https://chatgpt\.com/images/ecosystem/apps/deep_research_app/icon\.png"', body)))
    return False


def validate_native_receipt(raw, config, *, bridge_root, _allow_preparation=True, _allow_readonly_block=False):
    """Reject labels, missing files, cross-session proof and altered wire data."""
    try:
        if config.get('transport') != PROVIDER or not isinstance(raw, dict) or not _source_matches(raw, config):
            return False
        mode = raw.get('requested_mode')
        configured = config.get('devtools', {}).get('enabled_modes', {})
        enabled = configured.get(raw.get('provider'), ['chat']) if isinstance(configured, dict) else []
        if mode not in enabled or mode not in {'chat', 'pro', 'deep-research'}:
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
        session = raw['source']['transport_session_id']
        proof = _plain(diagnostic.get('receipt_path', ''))
        if (proof.parent != directory or not re.fullmatch(re.escape(identifier) + r'\.[A-Za-z0-9-]+\.receipts\.json', proof.name)
                or diagnostic.get('transport') != PROVIDER or diagnostic.get('request_id') != identifier
                or diagnostic.get('phase') not in {'send', 'commit', 'observe', 'confirm_plan'}
                or diagnostic.get('session_id') != session):
            return False
        bundle, digest = _json_file(proof, 32 * 1024 * 1024)
        if (digest != diagnostic.get('receipt_sha256')
                or digest != raw.get('evidence', {}).get('native_receipt_sha256')
                or bundle.get('schema') != 1 or bundle.get('transport') != PROVIDER
                or bundle.get('request_id') != identifier
                or bundle.get('session_id') != session
                or bundle.get('profile_evidence_sha256') != config['devtools']['profile_evidence_sha256']
                or bundle.get('phase') != diagnostic.get('phase')
                or bundle.get('source') != raw['source']
                or not SHA.fullmatch(str(bundle.get('contract_hash', '')))
                or bundle.get('contract_hash') != raw.get('resume', {}).get('contract_hash')
                or result_payload(bundle.get('result', {})) != result_payload(raw)):
            return False
        if config['devtools'].get('profile_binding_id') and not _binding_proof_valid(
                bundle.get('binding_proof'), config['devtools'], session=session,
                provider=raw['provider'], page_id=int(raw['source']['tab_id']), source_url=raw['source']['url']):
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
        if _allow_readonly_block:
            readonly=(raw.get('status')=='blocked' and raw.get('phase')=='commit'
                and all(raw.get('evidence',{}).get(key)==0 for key in ('phase_fill_count','phase_send_count','phase_plan_start_count'))
                and all(json.loads(record['request_json']).get('method')=='tools/call'
                    and json.loads(record['request_json']).get('params',{}).get('name')=='take_snapshot' for record in records))
            # This proves ONLY a read-only failed preflight, never mode selection
            # or delivery. The recovery caller separately validates original preparation.
            return readonly and any('WEB_CHAT_REQUEST:'+identifier in text for text in snapshots)
        if not _mode_selection_valid(raw, snapshots):
            # Research removes its composer chip after submission. Reuse only
            # the immutable prepared receipt for THIS UUID/contract, never a
            # general subscription badge or another job's successful mode.
            reference = raw.get('evidence', {}).get('mode_preparation_proof', {})
            prior_path = _plain(reference.get('receipt_path', ''))
            if (not _allow_preparation or raw.get('status') == 'prepared' or prior_path == proof
                    or prior_path.parent != directory or reference.get('phase') != 'send'
                    or reference.get('request_id') != identifier
                    or reference.get('transport') != PROVIDER):
                return False
            prior, prior_hash = _json_file(prior_path, 32 * 1024 * 1024)
            previous = dict(prior.get('result', {}))
            previous['evidence'] = dict(previous.get('evidence', {}), native_receipt_sha256=prior_hash)
            previous['diagnostics'] = {'native_transport': reference}
            if (prior_hash != reference.get('receipt_sha256') or reference.get('session_id') != prior.get('session_id')
                    or reference.get('session_id') != previous.get('source', {}).get('transport_session_id')
                    or prior.get('contract_hash') != bundle['contract_hash']
                    or previous.get('id') != identifier or previous.get('status') != 'prepared'
                    or previous.get('requested_mode') != mode
                    or previous.get('evidence', {}).get('mode_selection') != raw.get('evidence', {}).get('mode_selection')
                    or not validate_native_receipt(previous, config, bridge_root=root, _allow_preparation=False)):
                return False
        if raw.get('status') == 'prepared':
            return any('WEB_CHAT_REQUEST:' + identifier in text for text in snapshots)
        if raw.get('status') == 'completed':
            if mode=='deep-research':
                delivery=raw.get('evidence',{}).get('research_delivery',{})
                if (delivery.get('report_sha256')!=hashlib.sha256(raw.get('answer','').encode('utf-8')).hexdigest()
                        or raw.get('evidence',{}).get('factual_verification') is not False
                        or 'factual_accuracy_not_verified' not in raw.get('evidence',{}).get('quality_flags',[])):
                    return False
                terminal=next((body for body in snapshots if hashlib.sha256(body.encode()).hexdigest()==delivery.get('terminal_snapshot_sha256')),None)
                expanded=next((body for body in snapshots if hashlib.sha256(body.encode()).hexdigest()==delivery.get('expanded_snapshot_sha256')),None)
                if (not terminal or not expanded or 'Iframe "Investigación avanzada"' not in terminal
                        or not re.search(r'"Investigación completada en [^"\n]+"',terminal)
                        or 'button "Ampliar"' not in terminal or 'BEGIN_WEB_CHAT_RESPONSE:'+identifier not in terminal
                        or 'Iframe "Investigación avanzada"' not in expanded or 'button "Cerrar visualizador"' not in expanded
                        or 'button "Fuentes y actividad"' not in expanded or 'button "Exportar"' not in expanded):
                    return False
            def visible_marker(text,kind):
                marker=kind+'_WEB_CHAT_RESPONSE'
                if marker+':'+identifier in text: return True
                heading=re.search(r'heading "(?:ChatGPT dijo:|ChatGPT said:)"',text)
                if not heading: return False
                reply=text[heading.end():]
                composer=re.search(r'^[ \t]*uid=\d+_\d+ textbox\b',reply,re.M)
                if composer: reply=reply[:composer.start()]
                return bool(re.search(r'^[ \t]*uid=\d+_\d+ (?:(?:StaticText|paragraph|generic) )?"'+marker+r'"[ \t]*\r?\n'
                    r'[ \t]*uid=\d+_\d+ (?:(?:StaticText|paragraph|generic) )?":'+re.escape(identifier)+r'"[ \t]*$',reply,re.M))
            return any(visible_marker(text,'BEGIN') and visible_marker(text,'END') for text in snapshots)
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
        health, _ = _json_file(path, 65536)
        proof_path = _plain(health.get('proof_path', ''))
        if proof_path.parent != state.parent / 'devtools-health':
            return unknown
        proof, proof_hash = _json_file(proof_path, 131072)
        current = time.time() if now is None else float(now)
        age = current - _stamp(health.get('observed_at'))
        if (health.get('schema') != 1 or health.get('status') not in {'ready', 'unavailable'}
                or health.get('evidence_source') != 'chrome_devtools_mcp_service'
                or health.get('proof_sha256') != proof_hash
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
        stable = native.get('profile_binding_id')
        if stable:
            if (str(UUID(stable)) != stable or health.get('profile_binding_id') != stable
                    or proof.get('profile_binding_id') != stable
                    or not isinstance(health.get('session_id'), str)
                    or str(UUID(health['session_id'])) != health['session_id']):
                return unknown
            routes = proof.get('routes')
            if not isinstance(routes, dict) or not {'chatgpt', 'deepseek'} <= set(routes):
                return unknown
            for provider in ('chatgpt', 'deepseek'):
                claim = routes[provider]
                if not isinstance(claim, dict) or not _binding_proof_valid(claim, native,
                        session=health['session_id'], provider=provider, page_id=claim.get('page_id')):
                    return unknown
                if claim['page_id'] not in proof.get('approved_page_ids', []):
                    return unknown
            if routes['chatgpt']['page_id'] == routes['deepseek']['page_id']:
                return unknown
        elif (health.get('session_id') != native.get('session_id')
                or not isinstance(native.get('session_id'), str) or not native['session_id']):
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
