"""Visible-page driver for the two explicitly enrolled personal advisor tabs.

This driver uses only the restricted official MCP tools exposed by our owned
local service. No network scraping, cookies, evaluation or model courier.
"""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4

from devtools_worker import NativeWorkerError, TRANSPORT, digest, now, _atomic, _runtime, contract


def text(result):
    return "\n".join(block["text"] for block in result.get("content", []) if block.get("type") == "text")


def node(body, name, role=None):
    """Resolve one exact named AX node; ambiguity fails before input."""
    role_part = re.escape(role) + r" " if role else r"(?:\w+ )?"
    matches = re.findall(r'^[ \t]*uid=(\d+_\d+) ' + role_part + re.escape('"' + name + '"') + r'(?:[ \t].*)?$', body, re.M)
    if len(matches) != 1:
        raise NativeWorkerError("Control visible ausente o ambiguo: " + name)
    return matches[0]


def nodes_with_role(body, role):
    return re.findall(r'^\s*uid=(\d+_\d+) ' + re.escape(role) + r'(?: "([^"\n]*)")?([^\n]*)', body, re.M)


def page_url(body):
    found = re.findall(r'^uid=\d+_\d+ RootWebArea .* url="(https://[^"\n]+)"', body, re.M)
    if len(found) != 1:
        raise NativeWorkerError("La observación no identifica una única página")
    return found[0]


def composer_value(body, uid, expected=None):
    # Official formatter preserves literal multiline values. Stop only at the
    # following actual AX node; exact complete payload comparison is mandatory.
    marker = re.search(r'^\s*uid=' + re.escape(uid) + r' textbox[^\n]*', body, re.M)
    if marker is None:
        raise NativeWorkerError("El compositor esperado ya no está visible")
    tail = body[marker.start():]
    opening = tail.find('value="')
    next_node = re.search(r'\n\s*uid=\d+_\d+ ', tail)
    if opening < 0 or next_node and opening > next_node.start():
        return ""
    opening += len('value="')
    if expected is not None and tail[opening:].startswith(expected + '"'):
        # Prefix is insufficient: after the closing quote, only ordinary AX
        # attributes/newline are accepted, never more composer text.
        suffix = tail[opening + len(expected) + 1:]
        if suffix.startswith(("\n", "\r\n")) or not suffix:
            return expected
    closing = re.search(r'"(?=\r?\n\s*uid=|\r?\n##|\s*$)', tail[opening:])
    return tail[opening:opening + closing.start()] if closing else None


def response_text(body, request_id):
    """Extract only a complete native AX envelope, never echoed input text."""
    plain = "\n".join(visible_values(body))
    begin, end = "BEGIN_WEB_CHAT_RESPONSE:" + request_id, "END_WEB_CHAT_RESPONSE:" + request_id
    # DeepThink can discuss the required markers in reasoning paragraphs.
    # Only standalone marker lines delimit an answer, never quoted prose.
    matches = re.findall(r"^[ \t]*" + re.escape(begin) + r"[ \t]*\r?\n([\s\S]+?)\r?\n[ \t]*"
                         + re.escape(end) + r"[ \t]*$", plain, re.M)
    if len(matches) != 1:
        return None
    return matches[0].strip()


def visible_values(body):
    values = []
    for block in re.split(r'\n(?=\s*uid=\d+_\d+ )', body):
        match = re.match(r'^\s*uid=\d+_\d+ (?:(?:StaticText|paragraph|generic|heading) )?"([\s\S]*)"(?:\s+level="\d+")?\s*$', block)
        if match:
            values.append(match.group(1))
    return values


def payload_visible(body, payload):
    """Match all sent text after removing only AX wrappers and whitespace."""
    normalized = lambda value: re.sub(r'\s+', ' ', value).strip()
    return normalized(payload) in normalized('\n'.join(visible_values(body)))


def toggle_value(result):
    body = text(result).strip()
    blocks = re.findall(r'```(?:json)?\s*([\s\S]*?)\s*```', body)
    candidates = blocks if blocks else [body]
    values = []
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if value in ("true", "false") or type(value) is bool:
            values.append(value is True or value == "true")
    if len(values) != 1:
        raise NativeWorkerError("El control DeepThink no devolvió un booleano verificable")
    return values[0]


def terminal_control(body, provider, request_id):
    """A completed envelope is necessary but not itself a provider stop signal."""
    if provider == "deepseek":
        # Observed native DeepSeek completion exposes Read aloud after the
        # final exact marker node and before its now-empty composer. Reasoning
        # paragraphs may quote these markers, so their prose cannot qualify.
        marker = re.search(r'^[ \t]*uid=\d+_\d+ (?:(?:StaticText|paragraph|generic|heading) )?"'
                           + re.escape("END_WEB_CHAT_RESPONSE:" + request_id) + r'"[ \t]*$', body, re.M)
        if marker is None:
            return None
        tail = body[marker.end():]
        composer = re.search(r'textbox "(?:Mensaje a DeepSeek|Message DeepSeek)"', tail)
        if composer is None:
            return None
        terminal = re.search(r'button "(?:Leer en voz alta|Read aloud)"([^\n]*)', tail[:composer.start()])
        if terminal and not re.search(r'\bdisabled\b', terminal.group(1)):
            return "assistant_read_aloud_after_complete_envelope"
        return None
    if provider != "chatgpt":
        return None
    heading = re.search(r'heading "(?:ChatGPT dijo:|ChatGPT said:)"', body)
    if heading is None:
        return None
    reply = body[heading.end():]
    marker = "END_WEB_CHAT_RESPONSE:" + request_id
    end = reply.find(marker)
    if end < 0 or not re.search(r'button "(?:Copiar|Copy)"', reply[end + len(marker):]):
        return None
    return ("assistant_copy_button_and_completion_status" if '"Respuesta completada"' in body
            or '"Response completed"' in body else "assistant_copy_button_after_complete_envelope")


class BrowserDriver:
    def __init__(self, config, request):
        from devtools_service import RemoteMCP
        self.config, self.request = config, request
        self.native = config["devtools"]
        self.anchor = self.native["anchors"][request["provider"]]
        if self.native.get("service_config_file"):
            from devtools_launcher import ensure_service
            readiness = ensure_service(self.native["service_config_file"], self.native["state_file"],
                                       expected_session_id=self.native["session_id"], start=False)
            if not readiness.get("ready"):
                raise NativeWorkerError("Bridge service: " + str(readiness.get("reason", "not ready")))
        self.client = RemoteMCP(self.native["state_file"])
        if self.client.session_id != self.native["session_id"]:
            raise NativeWorkerError("El servicio cambió de sesión; debe volver a verificar sus pestañas personales")
        self.records, self.page_id = [], self.anchor["page_id"]
        self.inventory_metadata = []
        self.started, self.phase = time.monotonic(), ""
        self.effect_started = False
        self.current_body, self.composer_uid = "", None
        self.actual_ui_mode = None
        self.deep_think_observed = None
        self.restored_draft = False
        self.refresh_inventory()

    def call(self, name, args, timeout=20):
        receipt = self.client.call_tool(name, args, timeout=timeout)
        self.records.append(asdict(receipt))
        return receipt

    def refresh_inventory(self):
        receipt = self.client.call_tool("list_pages", {})
        # autoConnect inventories all profiles. Keep only its genuine hash
        # metadata; unrelated tab titles/URLs never enter a project receipt.
        self.inventory_metadata.append(receipt.metadata())
        url = self.client.authorize_page(self.page_id, receipt)
        if urlsplit(url).hostname != {"chatgpt": "chatgpt.com", "deepseek": "chat.deepseek.com"}[self.request["provider"]]:
            raise NativeWorkerError("La pestaña salió de su asesor autorizado")
        return url

    def snapshot(self, verbose=False):
        self.refresh_inventory()
        self.current_body = text(self.call("take_snapshot", {"pageId": self.page_id, "verbose": verbose}).result)
        page_url(self.current_body)
        return self.current_body

    def click(self, uid):
        self.call("click", {"pageId": self.page_id, "uid": uid})
        return self.snapshot()

    def escape(self):
        self.call("press_key", {"pageId": self.page_id, "key": "Escape"})
        return self.snapshot()

    def source(self, body):
        target = self.request["target"]
        return {"provider": TRANSPORT, "browser_family": "chrome", "profile_name": self.config["binding"]["profile_name"],
                "transport_session_id": self.client.session_id, "profile_evidence_sha256": self.native["profile_evidence_sha256"],
                "tab_id": str(self.page_id), "url": page_url(body), "advisor": self.request["advisor"],
                "resource_group": target["resource_group"], "account_email": target.get("expected_email"),
                "workspace_name": target.get("workspace_name"), "actual_ui_mode": self.actual_ui_mode}

    def identity(self):
        body = self.snapshot()
        if self.request["provider"] == "chatgpt":
            # The exact enrolled public handle + current workspace label is
            # corroborated by the owner's separate active-account settings proof.
            expected = self.anchor["profile_menu_label"]
            if not self.anchor.get("account_settings_sha256"):
                raise NativeWorkerError("Falta prueba de inscripción de la cuenta personal")
            body = self.click(node(body, "Abrir menú de perfil", "button"))
            node(body, expected, "menuitem")
            if not expected.endswith(" Cuenta personal"):
                raise NativeWorkerError("El espacio visible no es Personal")
            body = self.escape()
            work = re.search(r'button "Work"[^\n]*\bpressed\b', body)
            work = bool(work or 'textbox "Trabaja con ChatGPT"' in body)
            self.actual_ui_mode = "work" if work else "chat" if re.search(r'button "Chat"[^\n]*\bpressed\b', body) else "not_reported"
            if work and self.native.get("allow_work_advisory") is not True:
                raise NativeWorkerError("ChatGPT muestra Work; falta autorizar asesoría de texto en ese modo")
            return body, "enrolled_account_settings_and_fresh_profile_menu"
        name = self.anchor["display_name"]
        body = self.click(node(body, name))
        body = self.snapshot(verbose=True)
        body = self.click(node(body, "Configuración"))
        body = self.click(node(body, "Perfil", "button"))
        # Match only the current profile dialog, not sidebar history text.
        dialog = body[body.index(" dialog"):]
        if ('"Dirección de correo electrónico"' not in dialog or '"' + self.anchor["display_email"] + '"' not in dialog
                or '"' + name + '"' not in dialog):
            raise NativeWorkerError("El perfil visible DeepSeek no corresponde a la inscripción")
        self.actual_ui_mode = "chat"
        return self.escape(), "enrolled_personal_anchor_and_fresh_masked_profile"

    def check_deep_think(self, body, *, allow_change=False):
        if self.request["provider"] != "deepseek":
            return body
        def read(current):
            label = "Pensamiento Profundo" if '"Pensamiento Profundo"' in current else "DeepThink"
            uid = node(current, label)
            receipt = self.client.read_deep_think(self.page_id, uid)
            self.records.append(asdict(receipt))
            return toggle_value(receipt.result), uid
        current, uid = read(body)
        requested = self.request["deep_think"]
        if current is not requested and allow_change:
            body = self.click(uid)
            current, _ = read(body)
        if current is not requested:
            raise NativeWorkerError("DeepThink no coincide con el modo solicitado; no se cambia durante recuperación")
        self.deep_think_observed = current
        return body

    def _composer(self, body):
        names = {"chatgpt": ("Pregunta lo que quieras", "Preguntar a ChatGPT", "Trabaja con ChatGPT", "Mensaje a ChatGPT"),
                 "deepseek": ("Mensaje a DeepSeek", "Message DeepSeek")}[self.request["provider"]]
        all_boxes = nodes_with_role(body, "textbox")
        matches = [(uid, name) for uid, name, attrs in all_boxes if name in names]
        if not matches and len(all_boxes) == 1:
            matches = [(all_boxes[0][0], all_boxes[0][1])]
        if len(matches) != 1:
            raise NativeWorkerError("No hay un único compositor del asesor")
        self.composer_uid = matches[0][0]
        return self.composer_uid

    def put_text(self, uid, payload):
        if self.request["provider"] != "deepseek":
            self.call("fill", {"pageId": self.page_id, "uid": uid, "value": payload})
            return self.snapshot()
        if any(char in payload for char in "\r\n\t"):
            raise NativeWorkerError("La escritura DeepSeek no admite teclas de envío dentro del texto")
        body = self.click(uid)
        if composer_value(body, uid) not in ("", "\n"):
            raise NativeWorkerError("No se escribe sobre otro borrador DeepSeek")
        self.call("type_text", {"pageId": self.page_id, "text": payload}, timeout=60)
        body = self.snapshot()
        if composer_value(body, uid, payload) != payload:
            raise NativeWorkerError("La escritura real no coincide con el paquete completo")
        self.call("press_key", {"pageId": self.page_id, "key": "Tab"})
        body = self.click(uid)
        if composer_value(body, uid, payload) != payload:
            raise NativeWorkerError("DeepSeek perdió el borrador al cambiar el foco; no se enviará")
        return body

    def prepare(self, payload):
        self.phase = "send"
        body = self.snapshot()
        # The anchors are dedicated to the bridge, not arbitrary user chats.
        if self.request["provider"] == "chatgpt":
            # Current UI repeats the same action in the main navigation and
            # Recents. Only these exact two controls are accepted, first is top.
            matches = re.findall(r'^[ \t]*uid=(\d+_\d+) button "Nuevo chat"(?:[ \t].*)?$', body, re.M)
            if not 1 <= len(matches) <= 2:
                raise NativeWorkerError("Nuevo chat no corresponde a los controles observados")
            uid = matches[0]
        else:
            uid = node(body, "Nuevo chat")
        body = self.click(uid)
        body, basis = self.identity()
        body = self.check_deep_think(body, allow_change=True)
        uid = self._composer(body)
        if composer_value(body, uid) not in ("", "\n"):
            raise NativeWorkerError("El compositor ya contiene un borrador; se conserva")
        self.effect_started = True
        body = self.put_text(uid, payload)
        self.identity_basis = basis
        return {"source": self.source(body), "account_verified": True, "mode_verified": True,
                "composer_text": composer_value(body, uid, payload), "evidence_sha256": digest(self.records),
                "deep_think_observed": self.deep_think_observed,
                "mode_verification_basis": "bounded_text_advice_not_chat_experience" if self.actual_ui_mode == "work" else "standard_chat_advice"}

    def check_prepared(self, state, payload):
        self.phase = "commit"
        before = self.snapshot()
        uid = self._composer(before)
        if composer_value(before, uid, payload) != payload or page_url(before) != state["source"]["url"]:
            raise NativeWorkerError("La preparación visible cambió antes de verificar la identidad")
        body, basis = self.identity()
        body = self.check_deep_think(body)
        uid = self._composer(body)
        observed = composer_value(body, uid, payload)
        if (self.request["provider"] == "deepseek" and observed == ""
                and self.source(body) == state["source"]):
            # Observed DeepSeek behavior: opening its profile clears a draft.
            # Restore only the exact draft verified above, after exact account
            # verification; no web message has been sent by this operation.
            body = self.put_text(uid, payload)
            observed = composer_value(body, uid, payload)
            self.restored_draft = True
        self.identity_basis = basis
        return {"source": self.source(body), "account_verified": True, "mode_verified": True,
                "composer_text": observed}

    def commit(self, state, payload):
        # The durable caller intent is already fsynced before either input.
        body = self.click(self.composer_uid)
        if composer_value(body, self.composer_uid, payload) != payload:
            raise NativeWorkerError("El borrador cambió al enfocar; no se pulsó Enviar")
        self.call("press_key", {"pageId": self.page_id, "key": "Enter"})
        return self.observe(state, payload)

    def observe(self, state, payload):
        self.phase = self.phase or "observe"
        deadline = time.monotonic() + min(45, self.request["timeout_seconds"])
        previous = None
        fill_count = max(state.get("evidence", {}).get("fill_count", 1),
                         state.get("last", {}).get("evidence", {}).get("fill_count", 1)) + int(self.restored_draft)
        while True:
            body = self.snapshot()
            uid = self._composer(body)
            cleared = composer_value(body, uid) in ("", "\n")
            # The exact request marker must appear in this dedicated conversation.
            sent = cleared and payload_visible(body, payload)
            answer = response_text(body, self.request["id"]) if sent else None
            active = bool(re.search(r'(?:button|generic) "(?:Detener|Stop|Stop generating|Detener generación)"', body, re.I))
            terminal = terminal_control(body, self.request["provider"], self.request["id"])
            if answer and previous == answer and not active and terminal:
                # Two stable full snapshots and a terminal envelope are required.
                body, basis = self.identity()
                body = self.check_deep_think(body)
                answer_final = response_text(body, self.request["id"])
                if answer_final != answer:
                    raise NativeWorkerError("La respuesta cambió durante la verificación final")
                return {"status": "completed", "answer": answer, "source": self.source(body), "evidence": {
                    "verified": True, "send_verified": True, "context_match": True, "generation_active": False,
                    "completion_observed": True, "response_envelope_verified": True, "terminal_control": terminal,
                    "account_verified": True, "mode_verified": True, "profile_verified": True,
                    "fill_count": fill_count, "send_count": 1, "expected_payload_sha256": digest(payload),
                    "observed_payload_sha256": digest(payload), "identity_basis": basis,
                    "actual_ui_mode": self.actual_ui_mode, "deep_think_observed": self.deep_think_observed,
                    "draft_restored_after_identity_check": self.restored_draft}}
            if time.monotonic() >= deadline:
                return {"status": "pending" if sent else "unknown_effect", "answer": "", "source": self.source(body),
                        "evidence": {"verified": False, "send_verified": sent, "context_match": sent,
                                     "send_count": 1, "fill_count": fill_count, "actual_ui_mode": self.actual_ui_mode}}
            previous = answer
            time.sleep(1.5)

    def finish(self, result):
        calls = [json.loads(record["request_json"]) for record in self.records]
        result.setdefault("evidence", {}).update(
            phase_fill_count=sum(call.get("params", {}).get("name") in {"fill", "type_text"} for call in calls),
            phase_send_count=sum(call.get("params", {}).get("name") == "press_key"
                                 and call.get("params", {}).get("arguments", {}).get("key") == "Enter" for call in calls))
        fields = ("status", "id", "project", "provider", "advisor", "requested_mode", "source", "evidence", "answer", "pending_action", "resume", "phase")
        core = {key: result[key] for key in fields if key in result}
        core["evidence"] = {k: v for k, v in core.get("evidence", {}).items() if k != "native_receipt_sha256"}
        bundle = {"schema": 1, "transport": TRANSPORT, "request_id": self.request["id"], "contract_hash": contract(self.request),
                  "phase": result["phase"], "session_id": self.client.session_id,
                  "profile_evidence_sha256": self.native["profile_evidence_sha256"], "source": result.get("source"),
                  "result": core, "records": self.records, "inventory_metadata": self.inventory_metadata}
        path = _runtime(self.config) / (self.request["id"] + "." + str(uuid4()) + ".receipts.json")
        _atomic(path, bundle)
        return {"transport": TRANSPORT, "session_id": self.client.session_id, "request_id": self.request["id"],
                "phase": result["phase"], "receipt_path": str(path), "receipt_sha256": digest(path.read_text(encoding="utf-8"))}

    def close(self):
        self.client.close()
