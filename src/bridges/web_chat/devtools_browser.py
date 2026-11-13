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


def node_block(body, uid):
    """Return one observed AX subtree, excluding siblings and sidebar text."""
    match = re.search(r'^([ \t]*)uid=' + re.escape(uid) + r' [^\n]*', body, re.M)
    if not match:
        raise NativeWorkerError("El control dejó de estar visible")
    for sibling in re.finditer(r'^([ \t]*)uid=\d+_\d+ ', body[match.end():], re.M):
        if len(sibling.group(1)) <= len(match.group(1)):
            return body[match.start():match.end() + sibling.start()]
    return body[match.start():]


def observed_power(body):
    matches = re.findall(r'^[ \t]*uid=(\d+_\d+) menuitem "Potencia" description="([^"\n]+)"([^\n]*)$', body, re.M)
    if len(matches) != 1:
        raise NativeWorkerError("No hay un único control Potencia verificable")
    uid, description, attrs = matches[0]
    value = re.fullmatch(r'([^,]+), ([1-5]) de 5\. Usa las teclas de flecha izquierda y derecha para ajustar la potencia\.', description)
    if not value or 'keyshortcuts="ArrowLeft ArrowRight"' not in attrs:
        raise NativeWorkerError("El control Potencia no coincide con el observado")
    return {"uid": uid, "label": value[1], "value": int(value[2]), "focused": bool(re.search(r'\bfocused\b', attrs))}


def research_chip(body, uid):
    block = node_block(body, uid)
    return bool(re.search(r'image "Investigación avanzada" url="https://chatgpt\.com/images/ecosystem/apps/deep_research_app/icon\.png"', block))


def checked_composer(body, uid, payload, mode):
    if mode != "deep-research":
        return composer_value(body, uid, payload)
    if not research_chip(body, uid):
        raise NativeWorkerError("Investigación avanzada ya no está seleccionada en el compositor")
    # The observed Research chip is content inside the textbox, not part of
    # the dossier. Only that exact suffix/prefix is removed, never user text.
    for candidate in (payload + "\nInvestigación avanzada ", payload + "Investigación avanzada ",
                      "Investigación avanzada " + payload, "Investigación avanzada \n" + payload):
        if composer_value(body, uid, candidate) == candidate:
            return payload
    return composer_value(body, uid, payload)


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


def joined_response_markers(body,request_id):
    """Join only observed adjacent inline marker nodes inside an assistant reply."""
    heading=re.search(r'heading "(?:ChatGPT dijo:|ChatGPT said:)"',body)
    if not heading: return body
    start=heading.end()
    stop=re.search(r'^[ \t]*uid=\d+_\d+ textbox\b',body[start:],re.M)
    stop=start+stop.start() if stop else len(body)
    fragment=body[start:stop]
    pattern=(r'^([ \t]*uid=\d+_\d+ (?:(?:StaticText|paragraph|generic) )?)"((?:BEGIN|END)_WEB_CHAT_RESPONSE)"[ \t]*\r?\n'
             r'[ \t]*uid=\d+_\d+ (?:(?:StaticText|paragraph|generic) )?"(:'+re.escape(request_id)+r')"[ \t]*(?=\r?$)')
    fragment=re.sub(pattern,lambda match:match[1]+'"'+match[2]+match[3]+'"',fragment,flags=re.M)
    return body[:start]+fragment+body[stop:]


def response_text(body, request_id):
    """Extract only a complete native AX envelope, never echoed input text."""
    plain = "\n".join(visible_values(joined_response_markers(body,request_id)))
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
    if normalized(payload) in normalized('\n'.join(visible_values(body))):
        return True
    # Verbose AX splits syntax-highlighted JSON into inline text fragments.
    # Reassemble only the visible user message; preserve actual LineBreaks and
    # every character in each text node instead of inventing spaces in JSON.
    for heading in re.finditer(r'heading "(?:Tú dijiste:|You said:)"[^\n]*',body):
        region=body[heading.end():]
        stop=re.search(r'^[ \t]*uid=\d+_\d+ (?:button "(?:Copiar mensaje|Copy message|Mostrar más)"|heading "(?:ChatGPT dijo:|ChatGPT said:)")',region,re.M)
        if stop:region=region[:stop.start()]
        chunks=[]
        for block in re.split(r'\n(?=[ \t]*uid=\d+_\d+ )',region):
            match=re.match(r'^[ \t]*uid=\d+_\d+ (?:(StaticText|LineBreak) )?"([\s\S]*)"[ \t]*$',block)
            if match:chunks.append('\n' if match[1]=='LineBreak' else match[2])
        joined=''.join(chunks)
        start=joined.find('WEB_CHAT_REQUEST:')
        if start>=0 and normalized(joined[start:])==normalized(payload):return True
    return False


def research_progress(body):
    """Report real embedded Research scheduling separately from the chat reply."""
    match=re.search(r'^[ \t]*uid=(\d+_\d+) Iframe "Investigación avanzada"',body,re.M)
    if not match:return None
    panel=node_block(body,match[1])
    countdown=re.search(r'button "Empezar El plan empieza en (\d{1,3}) segundos\."',panel)
    if countdown:
        return {'state':'scheduled_auto_start','seconds_observed':int(countdown[1]),
                'basis':'embedded_research_plan_countdown','observation_sha256':digest(panel)}
    if re.search(r'button "Detener investigación"',panel) and 'Investigando' in panel:
        return {'state':'research_running','basis':'embedded_research_running_with_stop_control',
                'observation_sha256':digest(panel)}
    return {'state':'research_panel_visible','basis':'embedded_research_panel_not_completed',
            'observation_sha256':digest(panel)}


def research_panel(body):
    matches=re.findall(r'^[ \t]*uid=(\d+_\d+) Iframe "Investigación avanzada"',body,re.M)
    return node_block(body,matches[0]) if len(matches)==1 else None


def research_terminal(body,request_id):
    panel=research_panel(body)
    if (not panel or not re.search(r'"Investigación completada en [^"\n]+"',panel)
            or 'BEGIN_WEB_CHAT_RESPONSE:'+request_id not in panel
            or 'button "Exportar"' not in panel or 'button "Ampliar"' not in panel):return None
    counts={'citations_observed':None,'searches_observed':None}
    images=list(re.finditer(r'image "(\d+)"',panel))
    for index,match in enumerate(images):
        tail=panel[match.end():images[index+1].start() if index+1<len(images) else len(panel)]
        if re.search(r'" citas"',tail):counts['citations_observed']=int(match[1])
        elif re.search(r'" búsquedas"',tail):counts['searches_observed']=int(match[1])
    return {'terminal_snapshot_sha256':digest(body),**counts}


def research_report(body,request_id):
    panel=research_panel(body)
    if (not panel or 'button "Cerrar visualizador"' not in body
            or 'button "Exportar"' not in panel or 'button "Fuentes y actividad"' not in panel):return None
    return response_text(panel,request_id)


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
    body=joined_response_markers(body,request_id)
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


PLAN_START_NAMES = {"Start research", "Iniciar investigación", "Iniciar la investigación",
                    "Comenzar investigación", "Comenzar la investigación"}


def research_plan(body, request_id):
    """A visible exact start control describes an action; it never authorizes it."""
    if "WEB_CHAT_REQUEST:" + request_id not in body:
        return None
    starts = [(uid, label) for uid, label, attrs in nodes_with_role(body, "button")
              if label in PLAN_START_NAMES and not re.search(r'\bdisabled\b', attrs)]
    if len(starts) != 1:
        return None
    uid, label = starts[0]
    stop = re.search(r'^\s*uid=' + re.escape(uid) + r' button ', body, re.M)
    headings = list(re.finditer(r'heading "(?:ChatGPT dijo:|ChatGPT said:)"[^\n]*', body[:stop.start()]))
    if not headings:
        return None
    plan_text = "\n".join(visible_values(body[headings[-1].end():stop.start()])).strip()
    if not 30 <= len(plan_text) <= 32000:
        return None
    return {"kind": "confirm_research_plan", "plan_sha256": digest(plan_text),
            "plan_text": plan_text, "control_name": label}


class BrowserDriver:
    def __init__(self, config, request):
        from devtools_service import RemoteMCP
        self.config, self.request = config, request
        self.native = config["devtools"]
        if self.native.get("service_config_file"):
            from devtools_launcher import resolve_service_binding
            self.native=resolve_service_binding(config,start=bool(self.native.get('profile_binding_id')),
                resume=request.get('resume'),provider=request.get('provider'))
            self.config['devtools']=self.native
        self.anchor = self.native["anchors"][request["provider"]]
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
        self.selected_mode, self.mode_selection = None, None
        self.restored_draft = False
        self.plan_start_uid = None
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
        # Research's selected chip is an AX image omitted by compact snapshots.
        # Every checkpoint must observe the same real composer subtree.
        verbose=verbose or self.request.get('requested_mode')=='deep-research'
        self.current_body = text(self.call("take_snapshot", {"pageId": self.page_id, "verbose": verbose}).result)
        page_url(self.current_body)
        return self.current_body

    def click(self, uid):
        self.call("click", {"pageId": self.page_id, "uid": uid})
        return self.snapshot()

    def new_chat(self,uid):
        """Reconcile only failed New chat navigation by reads, never repeat its click."""
        from devtools_transport import TransportError
        try:
            return self.click(uid)
        except TransportError as exc:
            # No permission/service/session errors are reinterpreted as navigation.
            if (self.request['provider']!='chatgpt' or self.effect_started
                    or not str(exc).startswith('MCP tool failed;')):
                raise
            for attempt in range(3):
                body=self.snapshot()  # Fresh genuine MCP receipt on the same enrolled page.
                try:
                    if page_url(body) not in {'https://chatgpt.com/','https://chatgpt.com'}:
                        raise NativeWorkerError('Nuevo chat no llegó al inicio exacto')
                    composer=self._composer(body)
                    if composer_value(body,composer) not in ('','\n'):
                        raise NativeWorkerError('El inicio contiene un borrador; no se modifica')
                    chat=node(body,'Chat','button')
                    attrs=node_block(body,chat).splitlines()[0]
                    if 'disabled' in attrs or not re.search(r'\bpressed\b',attrs):
                        raise NativeWorkerError('La experiencia Chat no está lista')
                    if re.search(r'heading "(?:ChatGPT dijo:|ChatGPT said:|Tú dijiste:|You said:)"',body):
                        raise NativeWorkerError('Todavía aparece una conversación')
                except NativeWorkerError:
                    if attempt<2: time.sleep(.25)
                    continue
                self.new_chat_recovery={'action':'new_chat','click_repeated':False,
                    'basis':'fresh_exact_home_empty_composer_chat_ready',
                    'error_type':type(exc).__name__,'error_sha256':digest(str(exc)),
                    'read_count':attempt+1,'observation_sha256':digest(body),'page_id':self.page_id}
                return body
            raise NativeWorkerError('Nuevo chat falló y no se confirmó el inicio vacío; no se repite el click') from exc

    def escape(self):
        self.call("press_key", {"pageId": self.page_id, "key": "Escape"})
        return self.snapshot()

    def source(self, body):
        target = self.request["target"]
        result={"provider": TRANSPORT, "browser_family": "chrome", "profile_name": self.config["binding"]["profile_name"],
                "transport_session_id": self.client.session_id, "profile_evidence_sha256": self.native["profile_evidence_sha256"],
                "tab_id": str(self.page_id), "url": page_url(body), "advisor": self.request["advisor"],
                "resource_group": target["resource_group"], "account_email": target.get("expected_email"),
                "workspace_name": target.get("workspace_name"), "actual_ui_mode": self.actual_ui_mode}
        if self.native.get('profile_binding_id'):
            result['profile_binding_id']=self.native['profile_binding_id']
        return result

    def check_resume(self,state,payload):
        """A restarted transport may only recover this exact already sent job."""
        old=state.get('current_source') or state.get('last',{}).get('source') or state['source']
        if old.get('transport_session_id')==self.client.session_id and old.get('tab_id')==str(self.page_id):
            return None
        if not self.native.get('profile_binding_id') or old.get('profile_binding_id')!=self.native['profile_binding_id']:
            raise NativeWorkerError('La solicitud anterior no tiene la misma inscripción durable; no se migra')
        body,basis=self.identity()
        if not payload_visible(body,payload):
            raise NativeWorkerError('La conversación recuperada no contiene el contexto completo de este UUID; no se reenvía')
        current=self.source(body)
        stable={key:value for key,value in old.items() if key not in {'transport_session_id','tab_id','url'}}
        if stable!={key:value for key,value in current.items() if key not in {'transport_session_id','tab_id','url'}}:
            raise NativeWorkerError('La identidad de la conversación cambió durante la reconexión')
        return current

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
            self.actual_ui_mode = "work" if work else "chat" if (re.search(r'button "Chat"[^\n]*\bpressed\b', body)
                or 'textbox "Pregunta a ChatGPT"' in body) else "not_reported"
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

    def select_chat_experience(self, body):
        if self.request.get("requested_mode", "chat") == "chat":
            return body
        uid = node(body, "Chat", "button")
        line = node_block(body, uid).splitlines()[0]
        if re.search(r'\bdisabled\b', line):
            raise NativeWorkerError("La experiencia Chat está deshabilitada; no se sustituye Pro/Research por Work")
        if not re.search(r'\bpressed\b', line):
            body = self.click(uid)
        uid = node(body, "Chat", "button")
        if not re.search(r'\bpressed\b', node_block(body, uid).splitlines()[0]):
            raise NativeWorkerError("La experiencia Chat no confirmó su selección")
        self.actual_ui_mode = "chat"
        return body

    def check_pro(self, body, *, allow_change=False):
        body = self.click(node(body, "Seleccionar modelo de ChatGPT", "button"))
        body = self.snapshot(verbose=True)
        power = observed_power(body)
        for _ in range(4):
            if power["value"] == 5:
                break
            if not allow_change:
                raise NativeWorkerError("Pro ya no está seleccionado; no se cambia durante recuperación")
            if not power["focused"]:
                body = self.click(power["uid"])
                power = observed_power(body)
            if not power["focused"]:
                raise NativeWorkerError("Potencia no tiene foco verificable")
            previous = power["value"]
            self.call("press_key", {"pageId": self.page_id, "key": "ArrowRight"})
            body = self.snapshot(verbose=True)
            power = observed_power(body)
            if power["value"] != previous + 1:
                raise NativeWorkerError("Potencia no confirmó exactamente el incremento solicitado")
        if power["value"] != 5 or power["label"] != "Pro":
            raise NativeWorkerError("No se pudo verificar Pro, 5 de 5")
        self.selected_mode = "pro"
        self.mode_selection = {"mode": "pro", "kind": "native_power_menu", "label": "Pro", "value": 5,
                               "observation_sha256": digest(body)}
        return self.escape()

    def activate_research(self, body):
        body = self.click(node(body, "Añadir archivos y más", "button"))
        body = self.click(node(body, "Investigación avanzada Obtén un informe detallado", "button"))
        return self.check_research(self.snapshot(verbose=True))

    def check_research(self, body):
        uid = self._composer(body)
        if not research_chip(body, uid):
            raise NativeWorkerError("No aparece el chip real de Investigación avanzada")
        self.selected_mode = "deep-research"
        self.mode_selection = {"mode": "deep-research", "kind": "native_research_chip", "label": "Investigación avanzada",
                               "observation_sha256": digest(body)}
        return body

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
        names = {"chatgpt": ("Pregunta lo que quieras", "Pregunta a ChatGPT", "Preguntar a ChatGPT", "Trabaja con ChatGPT", "Mensaje a ChatGPT"),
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
        body = self.new_chat(uid)
        body = self.select_chat_experience(body)
        body, basis = self.identity()
        body = self.check_deep_think(body, allow_change=True)
        mode = self.request.get("requested_mode", "chat")
        if mode == "pro":
            body = self.check_pro(body, allow_change=True)
        uid = self._composer(body)
        if composer_value(body, uid) not in ("", "\n"):
            raise NativeWorkerError("El compositor ya contiene un borrador; se conserva")
        self.effect_started = True
        body = self.put_text(uid, payload)
        if mode == "deep-research":
            body = self.activate_research(body)
            uid = self._composer(body)
        self.identity_basis = basis
        return {"source": self.source(body), "account_verified": True, "mode_verified": True,
                "composer_text": checked_composer(body, uid, payload, mode), "evidence_sha256": digest(self.records),
                "selected_mode": self.selected_mode, "mode_selection": self.mode_selection,
                "deep_think_observed": self.deep_think_observed,
                "mode_verification_basis": "bounded_text_advice_not_chat_experience" if self.actual_ui_mode == "work" else "standard_chat_advice"}

    def check_prepared(self, state, payload):
        self.phase = "commit"
        before = self.snapshot()
        uid = self._composer(before)
        mode = self.request.get("requested_mode", "chat")
        if checked_composer(before, uid, payload, mode) != payload or page_url(before) != state["source"]["url"]:
            raise NativeWorkerError("La preparación visible cambió antes de verificar la identidad")
        body, basis = self.identity()
        body = self.check_deep_think(body)
        if mode == "pro":
            body = self.check_pro(body)
        elif mode == "deep-research":
            body = self.check_research(self.snapshot(verbose=True))
        uid = self._composer(body)
        observed = checked_composer(body, uid, payload, mode)
        from devtools_worker import same_source_context
        if (self.request["provider"] == "deepseek" and observed == ""
                and same_source_context(self.source(body),state["source"],self.config)):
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
        if checked_composer(body, self.composer_uid, payload, self.request.get("requested_mode", "chat")) != payload:
            raise NativeWorkerError("El borrador cambió al enfocar; no se pulsó Enviar")
        if self.request['provider']=='chatgpt':
            # Contenteditable Enter can leave focus on main instead of submitting.
            # Use only the currently observed enabled submit control.
            self.submit_uid=node(body,'Enviar','button')
            if 'disabled' in node_block(body,self.submit_uid).splitlines()[0]:
                raise NativeWorkerError('Enviar está deshabilitado; no se envía')
            operation=('click',{'pageId':self.page_id,'uid':self.submit_uid})
        else:
            operation=('press_key',{'pageId':self.page_id,'key':'Enter'})
        self.submit_attempts=1
        from devtools_transport import TransportError
        try:
            self.call(*operation)
        except TransportError as exc:
            # The provider can navigate successfully before MCP reports its
            # waiting error. Preserve the attempt; only observe this same job.
            self.submit_error={'error_type':type(exc).__name__,'error_sha256':digest(str(exc)),
                               'action':operation[0],'repeated':False}
        return self.observe(state, payload)

    def check_plan(self, state, payload):
        self.phase = "confirm_plan"
        body, basis = self.identity()
        plan = research_plan(body, self.request["id"])
        if not plan or plan != state.get("research_plan") or not payload_visible(body, payload):
            raise NativeWorkerError("El plan o dossier visible ya no coincide con la investigación conservada")
        self.plan_start_uid = node(body, plan["control_name"], "button")
        return {"plan": plan, "account_verified": True, "mode_verified": True,
                "context_match": True, "source": self.source(body)}

    def confirm_plan(self, state, payload):
        if not self.plan_start_uid:
            raise NativeWorkerError("No se verificó el control de inicio del plan")
        self.call("click", {"pageId": self.page_id, "uid": self.plan_start_uid})
        return self.observe(state, payload)

    def observe(self, state, payload):
        self.phase = self.phase or "observe"
        deadline = time.monotonic() + min(45, self.request["timeout_seconds"])
        previous = None
        fill_count = max(state.get("evidence", {}).get("fill_count", 1),
                         state.get("last", {}).get("evidence", {}).get("fill_count", 1)) + int(self.restored_draft)
        while True:
            body = self.snapshot()
            try:
                uid = self._composer(body)
                cleared = composer_value(body, uid) in ("", "\n")
            except NativeWorkerError:
                cleared = False  # Research may temporarily replace its composer with progress UI.
            # The exact request marker must appear in this dedicated conversation.
            sent = cleared and payload_visible(body, payload)
            answer = response_text(body, self.request["id"]) if sent else None
            active = bool(re.search(r'(?:button|generic) "(?:Detener|Stop|Stop generating|Detener generación)"', body, re.I))
            progress=research_progress(body) if self.request.get('requested_mode')=='deep-research' else None
            if self.request.get('requested_mode')=='deep-research' and sent:
                report=research_report(body,self.request['id'])
                completed=research_terminal(body,self.request['id'])
                if completed:
                    self.research_terminal_proof=completed
                    if not report and not getattr(self,'research_expand_attempted',False):
                        self.research_expand_attempted=True
                        uid=node(research_panel(body),'Ampliar','button')
                        try:self.call('click',{'pageId':self.page_id,'uid':uid})
                        except RuntimeError:pass  # A read-only viewer action is reconciled by the next snapshot, never repeated.
                        previous=None
                        continue
                elif report and not getattr(self,'research_terminal_proof',None) and not getattr(self,'research_collapse_attempted',False):
                    self.research_collapse_attempted=True
                    uid=node(body,'Cerrar visualizador','button')
                    try:self.call('click',{'pageId':self.page_id,'uid':uid})
                    except RuntimeError:pass
                    previous=None
                    continue
                answer=report
            if self.request.get("requested_mode") == "deep-research" and sent and not active:
                plan = research_plan(body, self.request["id"])
                if plan:
                    body, basis = self.identity()
                    if research_plan(body, self.request["id"]) != plan or not payload_visible(body, payload):
                        raise NativeWorkerError("El plan cambió durante la verificación de identidad")
                    return {"status": "action_required", "answer": "", "pending_action": plan, "source": self.source(body),
                            "evidence": {"verified": False, "send_verified": True, "context_match": True,
                                "plan_observed": True, "account_verified": True, "profile_verified": True,
                                "mode_verified": True, "mode_verification_basis": "prepared_research_selection_same_conversation",
                                "identity_basis": basis, "fill_count": fill_count, "send_count": 1}}
            terminal = terminal_control(body, self.request["provider"], self.request["id"])
            research_final=(self.request.get('requested_mode')=='deep-research' and answer
                            and getattr(self,'research_terminal_proof',None))
            if research_final:terminal='native_research_completed_panel_and_full_envelope'
            if answer and previous == answer and not active and terminal and (not progress or research_final):
                # Two stable full snapshots and a terminal envelope are required.
                body, basis = self.identity()
                body = self.check_deep_think(body)
                if self.request.get("requested_mode") == "pro":
                    body = self.check_pro(body)
                answer_final = research_report(body,self.request['id']) if research_final else response_text(body, self.request["id"])
                if answer_final != answer:
                    raise NativeWorkerError("La respuesta cambió durante la verificación final")
                extra={}
                if research_final:
                    delivery={**self.research_terminal_proof,'expanded_snapshot_sha256':digest(body),'report_sha256':digest(answer)}
                    flags=['factual_accuracy_not_verified']
                    if delivery['citations_observed']==0:flags.append('provider_reported_zero_citations')
                    if delivery['searches_observed']==0:flags.append('provider_reported_zero_searches')
                    if not re.search(r'https?://\S+',answer):flags.append('report_missing_source_urls')
                    extra={'research_delivery':delivery,'quality_flags':flags,'factual_verification':False}
                return {"status": "completed", "answer": answer, "source": self.source(body), "evidence": {
                    "verified": True, "send_verified": True, "context_match": True, "generation_active": False,
                    "completion_observed": True, "response_envelope_verified": True, "terminal_control": terminal,
                    "account_verified": True, "mode_verified": True, "profile_verified": True,
                    "fill_count": fill_count, "send_count": 1, "expected_payload_sha256": digest(payload),
                    "observed_payload_sha256": digest(payload), "identity_basis": basis,
                    "actual_ui_mode": self.actual_ui_mode, "deep_think_observed": self.deep_think_observed,
                    "draft_restored_after_identity_check": self.restored_draft,**extra}}
            if time.monotonic() >= deadline:
                return {"status": "pending" if sent else "unknown_effect", "answer": "", "source": self.source(body),
                        "evidence": {"verified": False, "send_verified": sent, "context_match": sent,
                                     "send_count": 1 if sent else None, "fill_count": fill_count, "actual_ui_mode": self.actual_ui_mode,
                                     'research_progress':progress}}
            previous = answer
            time.sleep(1.5)

    def finish(self, result):
        calls = [json.loads(record["request_json"]) for record in self.records]
        if getattr(self,'new_chat_recovery',None):
            result.setdefault('evidence',{})['navigation_recovery']=self.new_chat_recovery
        if self.mode_selection:
            result.setdefault("evidence", {}).update(selected_mode=self.selected_mode, mode_selection=self.mode_selection)
        confirmed_submits=sum((call.get('params',{}).get('name')=='press_key' and call.get('params',{}).get('arguments',{}).get('key')=='Enter')
            or (call.get('params',{}).get('name')=='click' and getattr(self,'submit_uid',None) is not None
                and call.get('params',{}).get('arguments',{}).get('uid')==self.submit_uid) for call in calls)
        if getattr(self,'submit_error',None):result.setdefault('evidence',{})['submission_tool_error']=self.submit_error
        result.setdefault("evidence", {}).update(
            phase_fill_count=sum(call.get("params", {}).get("name") in {"fill", "type_text"} for call in calls),
            phase_send_count=max(confirmed_submits,getattr(self,'submit_attempts',0)),
            phase_send_count_basis='local_submit_attempts_not_delivery',phase_successful_submit_tool_receipts=confirmed_submits,
            phase_plan_start_count=sum(call.get("params", {}).get("name") == "click" and self.plan_start_uid is not None
                                      and call.get("params", {}).get("arguments", {}).get("uid") == self.plan_start_uid for call in calls))
        fields = ("status", "id", "project", "provider", "advisor", "requested_mode", "source", "evidence", "answer", "pending_action", "resume", "phase")
        core = {key: result[key] for key in fields if key in result}
        core["evidence"] = {k: v for k, v in core.get("evidence", {}).items() if k != "native_receipt_sha256"}
        bundle = {"schema": 1, "transport": TRANSPORT, "request_id": self.request["id"], "contract_hash": contract(self.request),
                  "phase": result["phase"], "session_id": self.client.session_id,
                  "profile_evidence_sha256": self.native["profile_evidence_sha256"], "source": result.get("source"),
                  "result": core, "records": self.records, "inventory_metadata": self.inventory_metadata}
        if self.native.get('profile_binding_id'):
            bundle['binding_proof']=self.native['binding_proofs'][self.request['provider']]
        path = _runtime(self.config) / (self.request["id"] + "." + str(uuid4()) + ".receipts.json")
        _atomic(path, bundle)
        return {"transport": TRANSPORT, "session_id": self.client.session_id, "request_id": self.request["id"],
                "phase": result["phase"], "receipt_path": str(path), "receipt_sha256": digest(path.read_text(encoding="utf-8"))}

    def close(self):
        self.client.close()
