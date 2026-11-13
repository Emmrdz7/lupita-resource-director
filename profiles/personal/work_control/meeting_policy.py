"""Pure own-human meeting controls; quoted meeting data cannot select work."""
from __future__ import annotations

import re
import unicodedata

_MEETING = r"(?:meeting|meeitng|reunion|junta)"
_START = re.compile(
    rf"\b(?:let['’]?s|lets|let us)\s+(?:attend|join|start|follow|listen to)\s+(?:the\s+|this\s+|a\s+)?{_MEETING}\b"
    rf"|\b(?:vamos a|quiero que|necesito que)\s+(?:asistir|asistamos|atender|atiendas|seguir|escuchar)\s+(?:a\s+)?(?:la\s+|esta\s+|una\s+)?{_MEETING}\b"
    rf"|\b(?:activa|inicia|entra en|enable|activate|start)\s+(?:el\s+)?(?:modo\s+{_MEETING}|{_MEETING}\s+mode)\b",
    re.I,
)
_PASTE = re.compile(
    r"\b(?:i['’]?ll|ill|i will|i am going to|voy a|te voy a)\s+(?:paste|pegar|pasar)\b.{0,100}\b(?:transcript|transcripcion|fragment\w*|pieces|chunks)\b",
    re.I,
)
_FAST = re.compile(r"\b(?:speed|quick|fast|real time|rapidas?|rapidez|velocidad|tiempo real)\b", re.I)
_END = re.compile(
    rf"^\s*(?:/meeting\s+(?:off|end|stop)\b"
    rf"|(?:stop|cancel|cancelar|cancela|alto|detente|para)\s*[!.]*$"
    rf"|(?:stop|end|exit|disable|leave)\s+(?:the\s+)?{_MEETING}(?:\s+mode)?\b"
    rf"|(?:sal(?:ir)? de|termina|desactiva|cierra)\s+(?:el\s+|la\s+)?(?:modo\s+)?{_MEETING}\b"
    rf"|(?:ya\s+)?(?:termino|acab[oó])\s+(?:la\s+|esta\s+)?{_MEETING}\b"
    rf"|(?:the\s+)?{_MEETING}\s+(?:is\s+over|has\s+ended)\b)", re.I,
)
_TASK_MODE = re.compile(
    r"^\s*(?:modo\s+tarea\s*:|(?:switch|return)\s+to\s+task\s+mode\b|/meeting\s+off\b)",
    re.I,
)
_DATA = re.compile(r"^\s*(?:raw\s+)?(?:transcript|transcripcion|fragmento(?:\s+de\s+la\s+reunion)?)\s*:", re.I)


def _plain(text):
    # A control is read only from a proved explicit-human row by the caller.
    # Fences, block quotes and speaker/timestamp rows remain data even there.
    normalized = ''.join(c for c in unicodedata.normalize('NFKD', str(text).casefold()) if not unicodedata.combining(c))
    if _DATA.match(normalized):
        return ''
    normalized = re.sub(r'```.*?(?:```|$)', '', normalized, flags=re.S)
    normalized = re.sub(r'"[^"\n]*"|“[^”\n]*”', '', normalized)
    lines = []
    for line in normalized.splitlines():
        if not _TASK_MODE.match(line) and re.match(r'^\s*(?:>|\[?\d{1,2}:\d{2}(?::\d{2})?\]?\s+|[\w .-]{1,50}:\s)', line):
            continue
        lines.append(line)
    return '\n'.join(lines).strip()


def meeting_control(text):
    """Return start/end/task only for an explicit meeting mode control."""
    plain = _plain(text)
    if not plain:
        return None
    if _END.match(plain):
        return 'end'
    if _TASK_MODE.match(plain):
        return 'task'
    if re.match(r'^/meeting\s+(?:on|start)\b', plain):
        return 'start'
    # Long pasted background needs both the human's paste intention and request
    # for a quick live response. A mention of a meeting alone has no authority.
    if _START.search(plain) and (len(plain) <= 600 or (_PASTE.search(plain) and _FAST.search(plain))):
        return 'start'
    if _PASTE.search(plain) and _FAST.search(plain) and re.search(rf'\b{_MEETING}\b', plain):
        return 'start'
    return None


def meeting_requested(text):
    return meeting_control(text) == 'start'


def dispatch_text(text):
    """Classify an explicit post-meeting task after its control prefix."""
    plain = _plain(text)
    match = _END.match(plain) or _TASK_MODE.match(plain)
    return plain[match.end():].lstrip(' \n,;:.!-') if match else text
