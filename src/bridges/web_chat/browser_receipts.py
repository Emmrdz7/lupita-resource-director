"""Pure validation of a fresh, read-only mirror of an already sent web request.

The caller owns browser observation and private persistence. This module never
opens a browser, sends a prompt, or retains the complete UI/sidebar snapshot.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlsplit

class ConfigError(ValueError):
    """Standalone receipt validation failure."""


MAX_BODY_CHARS = 500_000
MAX_ANSWER_CHARS = 20_000
ORIGINS = {"deepseek": "chat.deepseek.com", "chatgpt": "chatgpt.com"}
ADVISORS = {"deepseek": "deepseek", "chatgpt-personal": "chatgpt",
            "chatgpt-enterprise-standard": "chatgpt", "chatgpt-enterprise-premium": "chatgpt"}
_WRAPPER = re.compile(
    r"^(?:\d+\s+)?(?:-\s+)?(?:paragraph|text|staticText|generic|container|AXListMarker|code|pre|heading|strong|emphasis|listitem|content list)"
    r"(?:\s+\([^)]*\))?(?::\s*|\s+|$)", re.I)
_MARKER = re.compile(r"(BEGIN|END)_WEB_CHAT_RESPONSE[ \t]*:[ \t]*(\S+)[ \t]*")
_EMAIL = re.compile(r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,63}")


class ReceiptError(ConfigError):
    """The current observation cannot prove a complete correlated recovery."""


def canonical_uuid(value: object) -> str:
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError) as exc:
        raise ReceiptError("La recuperación requiere un UUID canónico exacto") from exc
    return value


def _visible_lines(body: str) -> list[tuple[str, int]]:
    """Remove accessibility wrappers while keeping answer text/spacing intact."""
    result = []
    for index, raw in enumerate(body.splitlines()):
        stripped = raw.lstrip()
        wrapper = _WRAPPER.match(stripped)
        value = stripped[wrapper.end():] if wrapper else raw
        if value.startswith('"'):
            try:
                decoded, end = json.JSONDecoder().raw_decode(value)
                suffix = value[end:].strip()
                if isinstance(decoded, str) and (not suffix or suffix.startswith("[")):
                    value = decoded
            except ValueError:
                pass
        for line in value.splitlines() or [""]:
            result.append((line, index))
    return result


def _envelopes(body: str, request_id: str) -> tuple[str, int, int]:
    canonical_uuid(request_id)
    active: list[str] | None = None
    answers, last_end = [], -1
    for value, raw_index in _visible_lines(body):
        # ChatGPT may render the three protocol lines as one visible paragraph.
        # It still must be one complete, anchored pair with this exact UUID.
        inline = re.fullmatch(r'BEGIN_WEB_CHAT_RESPONSE[ \t]*:[ \t]*(\S+)\s+(.+?)\s+END_WEB_CHAT_RESPONSE[ \t]*:[ \t]*(\S+)', value.strip())
        if inline:
            begin_id, answer, end_id = inline.groups()
            if (begin_id != request_id or end_id != request_id or active is not None
                    or re.search(r'(?:BEGIN|END)_WEB_CHAT_RESPONSE\s*:', answer)
                    or not answer.strip() or len(answer) > MAX_ANSWER_CHARS):
                raise ReceiptError('El párrafo compacto contiene un par inválido o ambiguo')
            answers.append(answer.strip())
            last_end = raw_index
            continue
        marker = _MARKER.fullmatch(value.strip())
        if marker:
            kind, marker_id = marker.groups()
            if marker_id != request_id:
                raise ReceiptError("La respuesta contiene marcadores de otro UUID")
            if kind == "BEGIN":
                if active is not None:
                    raise ReceiptError("Los marcadores de respuesta están anidados o desordenados")
                active = []
            else:
                if active is None:
                    raise ReceiptError("Existe un cierre de respuesta sin apertura")
                answer = "\n".join(active).strip()
                if not answer or len(answer) > MAX_ANSWER_CHARS:
                    raise ReceiptError("La respuesta está vacía o excede el límite")
                answers.append(answer)
                last_end = raw_index
                active = None
        elif re.match(r"^(?:BEGIN|END)_WEB_CHAT_RESPONSE\b", value.strip()):
            raise ReceiptError("Hay un marcador de respuesta incompleto o inválido")
        elif active is not None and re.search(r"(?:BEGIN|END)_WEB_CHAT_RESPONSE[ \t]*:[ \t]*"
                       + re.escape(request_id) + r"(?:[ \t]|$)", value):
            raise ReceiptError("Un marcador correlacionado está truncado o incrustado en texto")
        elif active is not None:
            active.append(value)
        # Provider reasoning/prompt prose may mention the protocol UUID in a
        # sentence. Outside an open envelope it is not an answer or delimiter.
        # Only anchored markers above may start/end a response; malformed or
        # nested anchored markers still fail, and terminal UI is checked later.
    if active is not None or not answers:
        raise ReceiptError("No existe una respuesta íntegra para esta solicitud")
    if any(answer != answers[0] for answer in answers[1:]):
        raise ReceiptError("Las respuestas duplicadas son contradictorias")
    return answers[0], len(answers), last_end


def response_from_state(body: str, request_id: str) -> str | None:
    """Accept sequential, complete identical envelopes; never merge fragments."""
    try:
        return _envelopes(body, request_id)[0]
    except (ReceiptError, AttributeError, TypeError):
        return None


def control_lines(body: str) -> list[str]:
    return [line.strip() for line in body.splitlines()
            if re.match(r"^\s*(?:\d+\s+)?(?:-\s+)?(?:button|progressbar|status|tooltip)\b", line, re.I)]


def generation_active(body: str) -> bool:
    return any(re.search(r"\b(?:Stop generating|Stop thinking|Stop response|Detener(?: generación| respuesta)?|Generating|Thinking|Pensando|Generando)\b", line, re.I)
               or re.search(r"\bbutton\s+\"Stop\"", line, re.I)
               for line in control_lines(body))


def terminal_control(body: str, request_id: str | None = None) -> str | None:
    """A real control after the last complete envelope, not prose mentioning it."""
    remaining = body
    if request_id is not None:
        try:
            _, _, last_end = _envelopes(body, request_id)
        except ReceiptError:
            return None
        remaining = "\n".join(body.splitlines()[last_end + 1:])
    for line in control_lines(remaining):
        match = re.search(r"\b(?:button|tooltip)\b.*?\b(Copy|Copiar|Regenerate|Regenerar|Retry|Reintentar|Read aloud|Leer en voz alta)\b", line, re.I)
        if match:
            # Retain only the observed terminal action, never unrelated UI text.
            return match.group(1)
    return None


def _conversation_key(url: object, provider: str) -> tuple[str, str]:
    if not isinstance(url, str) or not url or any(char.isspace() for char in url):
        raise ReceiptError("La recuperación requiere la URL real de la conversación")
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.hostname != ORIGINS[provider]
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or not parsed.path or parsed.path == "/"
                or "\\" in url or any(ord(char) < 32 for char in url)):
            raise ValueError
    except (ValueError, KeyError) as exc:
        raise ReceiptError("El origen de la conversación no está autorizado") from exc
    return "https://" + parsed.hostname, parsed.path


def _handle(value: object, name: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or any(ord(c) < 32 for c in value):
        raise ReceiptError(f"Falta la identidad real de {name}")
    return value


def _visible_menu_names(body: str, menu_name: str) -> list[str] | None:
    menu_indent, names = None, []
    for raw in body.splitlines():
        indent = len(raw.expandtabs(4)) - len(raw.expandtabs(4).lstrip())
        if menu_indent is not None and raw.strip() and indent <= menu_indent:
            return names
        menu = re.match(r'^\s*(?:\d+\s+)?(?:-\s+)?menu\s+("(?:[^"\\]|\\.)*")(?:\s+\[[^\]]+\])*\s*:?\s*$', raw)
        if menu and json.loads(menu.group(1)) == menu_name:
            menu_indent = indent
            continue
        item = re.match(r'^\s*(?:\d+\s+)?(?:-\s+)?menuitem\s+("(?:[^"\\]|\\.)*")', raw)
        if menu_indent is not None and item:
            names.append(json.loads(item.group(1)))
    return names if menu_indent is not None else None


def _checked_identity(body: str, target: dict, receipt: object) -> dict:
    if not isinstance(receipt, dict):
        raise ReceiptError("ChatGPT requiere el recibo real de checkmark de cuenta y espacio")
    menu_name, rows = receipt.get("menu_name"), receipt.get("rows")
    if (menu_name not in target.get("account_menus", []) or not isinstance(rows, list)
            or not 1 <= len(rows) <= 30):
        raise ReceiptError("El recibo de identidad no corresponde al menú enrolado")
    email, selected = None, []
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"name", "checkmarked"}
                or not isinstance(row["name"], str) or not 1 <= len(row["name"]) <= 254
                or type(row["checkmarked"]) is not bool):
            raise ReceiptError("El recibo de checkmark contiene filas inválidas")
        name = row["name"]
        if _EMAIL.fullmatch(name):
            email = name.casefold()
        if row["checkmarked"]:
            if email is None or "@" in name:
                raise ReceiptError("El checkmark no identifica un espacio bajo su cuenta")
            selected.append((email, name))
    if _visible_menu_names(body, menu_name) != [row["name"] for row in rows]:
        raise ReceiptError("El recibo de identidad no está anclado al mismo estado completo")
    if selected != [(target.get("expected_email"), target.get("workspace_name"))]:
        raise ReceiptError("La cuenta o espacio activo no coincide con el destino enrolado")
    return {"workspace_kind": target.get("workspace_kind"), "workspace_name": selected[0][1],
            "account_email": selected[0][0], "control": {"role": "menuitem", "name": selected[0][1],
            "selected": True, "checkmark": "visible_svg"}}


def build_recovery_receipt(*, request_id: str, advisor: str, config: dict,
                           send_fact: dict, observation: dict,
                           identity_validator: Callable[[str, dict, object], dict | None] | None = None,
                           observed_at: str | None = None) -> dict[str, Any]:
    """Validate a read-only observation and return a minimal private receipt.

    observation has body, source and full_state=True. For GPT its
    identity_receipt contains the configured menu_name and actual visible SVG
    checkmark rows; the rows must match the same full snapshot. A callback may
    impose additional installed-worker validation, never bypass these checks.
    """
    identifier = canonical_uuid(request_id)
    provider = ADVISORS.get(advisor)
    targets = config.get("advisors", {}) if isinstance(config, dict) else {}
    target = targets.get(advisor) if isinstance(targets, dict) else None
    binding = config.get("binding", {}) if isinstance(config, dict) else {}
    if (not isinstance(config, dict) or provider is None or config.get("allowed_projects") != ["lupita"]
            or not isinstance(target, dict) or target.get("enabled") is not True
            or target.get("provider") != provider or not isinstance(binding, dict)
            or binding.get("browser_family") != "chrome"):
        raise ReceiptError("El destino no pertenece al Bridge Master enrolado")
    if (not isinstance(send_fact, dict) or send_fact.get("project") != "lupita"
            or send_fact.get("id") != identifier or send_fact.get("advisor") != advisor
            or send_fact.get("send_verified") is not True):
        raise ReceiptError("Falta el envío verificado de esta solicitud Master")
    original = send_fact.get("source")
    source = observation.get("source") if isinstance(observation, dict) else None
    if not isinstance(original, dict) or not isinstance(source, dict):
        raise ReceiptError("La recuperación requiere las dos fuentes observadas")
    extension = _handle(binding.get("extension_instance_id"), "la extensión enrolada")
    if (original.get("provider") != "codex-cua-extension"
            or original.get("extension_instance_id") != extension or source.get("extension_instance_id") != extension
            or source.get("provider") != "codex-cua-extension" or source.get("browser_family") != "chrome"
            or source.get("profile_name") not in (None, binding.get("profile_name"))):
        raise ReceiptError("La extensión o perfil observado no coincide con el enrolado")
    if any(source.get(key) not in (None, wanted) for key, wanted in
           (("advisor", advisor), ("resource_group", target.get("resource_group")))):
        raise ReceiptError("La fuente observada declara otro asesor")
    original_tab = _handle(original.get("tab_id"), "la pestaña original")
    observer_tab = _handle(source.get("tab_id"), "la pestaña observadora")
    browser_id = _handle(source.get("browser_id"), "el navegador observador")
    if observation.get("original_tab_id", original_tab) != original_tab:
        raise ReceiptError("La pestaña original no coincide con el envío verificado")
    if _conversation_key(original.get("url"), provider) != _conversation_key(source.get("url"), provider):
        raise ReceiptError("La recuperación salió del origen o ruta exactos del envío")
    body = observation.get("body")
    if (not isinstance(body, str) or not body or len(body) > MAX_BODY_CHARS or "\x00" in body
            or observation.get("full_state") is not True or observation.get("truncated") is True
            or observation.get("is_diff") is True or observation.get("submitted") is True
            or observation.get("read_only") is False):
        raise ReceiptError("Se requiere una observación completa y de solo lectura")
    # DOM snapshots may flatten the prompt's first newline into a space. Only a
    # leading exact UUID with a real boundary can correlate that visible row.
    request_marker = re.compile(r"WEB_CHAT_REQUEST[ \t]*:[ \t]*" + re.escape(identifier) + r"(?:[ \t]|$)")
    if not any(request_marker.match(line.strip()) for line, _ in _visible_lines(body)):
        raise ReceiptError("La solicitud UUID no está visible en el estado actual")
    answer, duplicates, _ = _envelopes(body, identifier)
    terminal = terminal_control(body, identifier)
    if not terminal or generation_active(body):
        raise ReceiptError("La respuesta todavía no tiene un control terminal sin generación")
    identity = None
    if provider == "chatgpt":
        identity = _checked_identity(body, target, observation.get("identity_receipt"))
        if identity_validator is not None:
            validated = identity_validator(body, target, observation.get("identity_receipt"))
            if validated != identity:
                raise ReceiptError("El validador instalado no acredita la identidad observada")
        if (source.get("account_email") not in (None, identity["account_email"])
                or source.get("workspace_name") not in (None, identity["workspace_name"])):
            raise ReceiptError("La fuente contradice el checkmark de identidad observado")
    stamp = observed_at or observation.get("observed_at") or datetime.now(timezone.utc).isoformat()
    try:
        parsed_stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if parsed_stamp.tzinfo is None:
            raise ValueError
        body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    except (ValueError, TypeError, AttributeError, UnicodeError) as exc:
        raise ReceiptError("La fecha o el estado observado no es válido") from exc
    recovered_source = {"provider": "codex-cua-extension", "browser_family": "chrome",
        "browser_id": browser_id, "profile_name": source.get("profile_name"), "extension_instance_id": extension,
        "tab_id": observer_tab, "observer_tab_id": observer_tab, "original_tab_id": original_tab,
        "url": source["url"], "advisor": advisor, "resource_group": target.get("resource_group"),
        "account_email": identity["account_email"] if identity else None,
        "workspace_name": identity["workspace_name"] if identity else None}
    return {"schema": 1, "id": identifier, "project": "lupita", "advisor": advisor, "provider": provider,
        "status": "completed", "answer": answer, "reason": "Respuesta íntegra recuperada por lectura de la misma conversación",
        "tab_id": original_tab, "observer_tab_id": observer_tab, "original_tab_id": original_tab,
        "source": recovered_source, "observed_at": stamp, "provenance": "mirror_visible_ui_recovery",
        "body_sha256": body_hash, "body_chars": len(body),
        "evidence": {"verified": True, "send_verified": False, "read_only_recovery": True,
            "profile_verified": True, "request_visible": True, "response_envelope_verified": True,
            "response_envelope_count": duplicates, "terminal_control": terminal, "generation_active": False,
            "account_verified": identity is not None, "workspace_verified": identity is not None,
            "workspace": identity, "final_state_sha256": body_hash}}
