"""Pure strict extraction of AGY's native explicit-human request envelope."""
from __future__ import annotations
import hashlib
import re

_TAGS = ('<USER_REQUEST>', '</USER_REQUEST>', '<ADDITIONAL_METADATA>', '</ADDITIONAL_METADATA>')
_ENVELOPE = re.compile(
    r'<USER_REQUEST>\r?\n(?P<request>[\s\S]*?)\r?\n</USER_REQUEST>'
    r'(?:\r?\n<ADDITIONAL_METADATA>\r?\n[\s\S]*?\r?\n</ADDITIONAL_METADATA>)?'
    r'(?:\r?\n)*\Z'
)


def extract_human_request(content):
    """Unwrap exactly once after caller proves native source and session scope.

    Plain historical content stays supported. Ambiguous reserved tags go to the
    gateway; there is no arbitrary-text fallback or recursive unwrapping.
    """
    if not isinstance(content, str):
        raise ValueError('human_content_type')
    raw_sha256 = hashlib.sha256(content.encode('utf-8')).hexdigest()
    if not any(tag in content for tag in _TAGS):
        return {'text': content, 'raw_content_sha256': raw_sha256, 'envelope': 'plain'}
    if not content.startswith('<USER_REQUEST>') or content.count('<USER_REQUEST>') != 1 or content.count('</USER_REQUEST>') != 1:
        raise ValueError('ambiguous_native_user_envelope')
    if content.count('<ADDITIONAL_METADATA>') != content.count('</ADDITIONAL_METADATA>') or content.count('<ADDITIONAL_METADATA>') > 1:
        raise ValueError('ambiguous_native_metadata_envelope')
    match = _ENVELOPE.fullmatch(content)
    if match is None:
        raise ValueError('malformed_native_user_envelope')
    request = match.group('request')
    if any(tag in request for tag in _TAGS):
        raise ValueError('nested_native_user_envelope')
    return {'text': request, 'raw_content_sha256': raw_sha256, 'envelope': 'native_user_request'}
