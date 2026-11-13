"""Trusted visible-workspace destinations, independent of execution quotas."""
from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timezone


class TargetError(ValueError):
    pass


DEFAULT_ADVISORS = {
    "chatgpt-personal": {
        "provider": "chatgpt", "workspace_kind": "personal", "workspace_name": "Cuenta personal",
        "resource_group": "chatgpt-personal", "enabled": False, "identity_controls": [],
        "expected_email": None, "account_menus": [],
    },
    "chatgpt-enterprise-standard": {
        "provider": "chatgpt", "workspace_kind": "enterprise", "workspace_name": None,
        "resource_group": "chatgpt-enterprise", "enabled": False, "identity_controls": [],
        "seat_type": "standard", "seat_status": "unverified", "seat_verified_at": None,
        "expected_email": None, "account_menus": [],
    },
    "chatgpt-enterprise-premium": {
        "provider": "chatgpt", "workspace_kind": "enterprise", "workspace_name": None,
        "resource_group": "chatgpt-enterprise", "enabled": False, "identity_controls": [],
        "seat_type": "premium", "seat_status": "unverified", "seat_verified_at": None,
        "expected_email": None, "account_menus": [],
    },
    "deepseek": {
        "provider": "deepseek", "workspace_kind": "provider-account", "workspace_name": None,
        "resource_group": "deepseek", "enabled": False, "identity_controls": [], "expected_email": None,
    },
}


def advisors_for(config: dict) -> dict:
    values = config.get("advisors", DEFAULT_ADVISORS)
    if not isinstance(values, dict) or not values or set(values) - DEFAULT_ADVISORS.keys():
        raise TargetError("Registro de destinos web inválido.")
    output = {}
    for identity, raw in values.items():
        if not isinstance(raw, dict) or set(raw) - {
            "provider", "workspace_kind", "workspace_name", "resource_group", "enabled", "identity_controls", "alias_of", "seat_note",
            "seat_type", "seat_status", "seat_verified_at",
            "expected_email", "account_menus",
        }:
            raise TargetError("Contrato de destino web inválido.")
        item = {**copy.deepcopy(DEFAULT_ADVISORS[identity]), **raw}
        expected = DEFAULT_ADVISORS[identity]
        if (item["provider"] != expected["provider"] or item["workspace_kind"] != expected["workspace_kind"]
                or type(item["enabled"]) is not bool or item["resource_group"] != expected["resource_group"]):
            raise TargetError("El destino no puede cambiar proveedor ni grupo de cuota.")
        if item["workspace_name"] is not None and (not isinstance(item["workspace_name"], str)
                or not 1 <= len(item["workspace_name"]) <= 160 or any(ord(c) < 32 for c in item["workspace_name"])):
            raise TargetError("Nombre de espacio de trabajo inválido.")
        controls = item["identity_controls"]
        if not isinstance(controls, list) or len(controls) > 6:
            raise TargetError("Controles de identidad inválidos.")
        for control in controls:
            if (not isinstance(control, dict) or set(control) != {"role", "name", "selected"}
                    or control["role"] not in {"menuitem", "menuitemradio", "button"}
                    or not isinstance(control["name"], str) or not 1 <= len(control["name"]) <= 200
                    or type(control["selected"]) is not bool):
                raise TargetError("Control de identidad no verificable.")
        expected_email = item.get("expected_email")
        if expected_email is not None and (not isinstance(expected_email, str)
                or not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,63}", expected_email)
                or len(expected_email) > 254):
            raise TargetError("El correo de identidad debe ser exacto y estar normalizado.")
        if item["provider"] == "chatgpt" and item["enabled"] and not expected_email:
            raise TargetError("Falta el correo exacto del usuario ChatGPT autorizado.")
        account_menus = item.get("account_menus", [])
        if (not isinstance(account_menus, list) or len(account_menus) > 4
                or any(not isinstance(name, str) or not 1 <= len(name) <= 200 or any(ord(c) < 32 for c in name) for name in account_menus)
                or len(set(account_menus)) != len(account_menus)):
            raise TargetError("Menús visibles de cuenta inválidos.")
        if identity.startswith("chatgpt-enterprise") and item["enabled"] and not item["workspace_name"]:
            raise TargetError("El destino empresarial necesita el nombre exacto del espacio.")
        if identity.startswith("chatgpt-enterprise"):
            if item.get("seat_type") != expected["seat_type"] or item.get("seat_status") not in {"assigned", "available_unassigned", "unverified", "unassigned"}:
                raise TargetError("Estado del puesto empresarial inválido.")
            if item["enabled"] and (item["seat_status"] != "assigned" or not isinstance(item.get("seat_verified_at"), str)):
                raise TargetError("El puesto empresarial no está asignado y verificado para este usuario.")
            if item.get("seat_verified_at") is not None:
                try:
                    observed = datetime.fromisoformat(item["seat_verified_at"].replace("Z", "+00:00"))
                    if observed.tzinfo is None:
                        raise ValueError("Missing timezone")
                except (ValueError, TypeError, AttributeError) as exc:
                    raise TargetError("La evidencia del puesto requiere fecha y zona horaria válidas.") from exc
                if observed > datetime.now(timezone.utc):
                    raise TargetError("La fecha de verificación del puesto no puede estar en el futuro.")
        if item.get("alias_of") not in (None, "chatgpt-enterprise-standard"):
            raise TargetError("Alias de destino inválido.")
        output[identity] = item
    return output


def target_for(config: dict, provider: str, advisor: str | None = None) -> tuple[str, dict]:
    if advisor is not None and (not isinstance(advisor, str) or not advisor):
        raise TargetError("El identificador del destino web debe ser texto no vacío.")
    identity = advisor or ("chatgpt-personal" if provider == "chatgpt" else "deepseek")
    values = advisors_for(config)
    if identity not in values or values[identity]["provider"] != provider:
        raise TargetError("El destino no corresponde al proveedor solicitado.")
    target = values[identity]
    if not target["enabled"]:
        raise TargetError("Este destino web está pendiente de verificar; no se envió ninguna consulta.")
    # The stored contract contains the exact destination and verification controls.
    return identity, copy.deepcopy(target)


def control_identity(body: str, target: dict) -> dict | None:
    """Identity comes only from named UI controls, never prompt/answer prose."""
    if target["provider"] != "chatgpt":
        return {"workspace_kind": "provider-account", "workspace_name": None, "control": None}
    active_menu_indent = None
    workspace_control = None
    for raw in body.splitlines():
        indent = len(raw.expandtabs(4)) - len(raw.expandtabs(4).lstrip())
        profile_menu = re.match(r'^\s*(?:\d+\s+)?(?:-\s+)?menu\s+"(?:Abrir menú de perfil|Open profile menu)"\s+\[active\]\s*:?\s*$', raw)
        if profile_menu:
            active_menu_indent = indent
            continue
        if active_menu_indent is not None and raw.strip() and indent <= active_menu_indent:
            active_menu_indent = None
        match = re.match(r'^\s*(?:\d+\s+)?(?:-\s+)?(menuitemradio|menuitem|button)\s+("(?:[^"\\]|\\.)*")(.*)$', raw)
        if not match:
            continue
        if active_menu_indent is None:
            continue  # A label elsewhere on the page cannot prove the active account.
        try:
            label = json.loads(match.group(2))
        except ValueError:
            continue
        role, flags = match.group(1), match.group(3)
        for expected in target.get("identity_controls", []):
            if role != expected["role"] or label != expected["name"]:
                continue
            selected = bool(re.search(r'\[(?:checked|selected)(?:\s*[:=]\s*true)?\]', flags, re.I))
            if expected["selected"] and not selected:
                continue
            workspace_control = {"role": role, "name": label, "selected": selected}
    if workspace_control is None:
        return None
    return {"workspace_kind": target["workspace_kind"], "workspace_name": target["workspace_name"], "control": workspace_control}


VISIBLE_CHECK_PATH = "M12.7216 2.99666C12.8863 2.75824 13.2125 2.69837 13.4511 2.86287C13.6895 3.0274 13.75 3.35377 13.5858 3.59236L7.20011 12.8472C6.97922 13.1685 6.52057 13.2111 6.24405 12.9361L2.45987 9.18123C2.25451 8.97704 2.25305 8.64475 2.45694 8.43904C2.66115 8.23343 2.99433 8.23205 3.20011 8.43611L6.62296 11.8326L12.7216 2.99666Z"
VISIBLE_CHECK_SPRITE = r"^\/cdn\/assets\/icons-[a-f0-9]{8,64}\.svg#checkmark-lg-light-16$"


def account_menu_code(name: str) -> str:
    """Exact read-only extraction of rendered menu row labels and visible checkmarks."""
    return ('nodeRepl.write(JSON.stringify(await chatTab.playwright.getByRole("menu", {name:' + json.dumps(name, ensure_ascii=False)
        + ',exact:true}).evaluate(el => Array.from(el.querySelectorAll(\'[role="menuitem"]\')).map(row => '
        + '({name:row.innerText.trim(),checkmarked:Array.from(row.querySelectorAll(\'svg path\')).some(p => '
        + 'p.getAttribute(\'d\') === ' + json.dumps(VISIBLE_CHECK_PATH)
        + ') || Array.from(row.querySelectorAll(\'svg use\')).some(u => /' + VISIBLE_CHECK_SPRITE
        + '/.test(u.getAttribute(\'href\') || \'\'))})))));')


def account_menu_read(code: str, target: dict) -> str | None:
    return next((name for name in target.get("account_menus", []) if code.strip() == account_menu_code(name)), None)


def selected_account(rows: object) -> tuple[str, str] | None:
    """Read only the unique visibly checked row under its preceding email heading."""
    if not isinstance(rows, list) or not 1 <= len(rows) <= 30:
        return None
    email, selected = None, []
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"name", "checkmarked"} or not isinstance(row["name"], str)
                or not 1 <= len(row["name"]) <= 254 or type(row["checkmarked"]) is not bool):
            return None
        name = row["name"]
        if re.fullmatch(r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,63}", name):
            email = name.casefold()
        if row["checkmarked"]:
            if email is None or "@" in name:
                return None
            selected.append((email, name))
    return selected[0] if len(selected) == 1 else None


def account_identity(rows: object, target: dict) -> dict | None:
    """Bind the unique rendered selected workspace to the exact enrolled member."""
    selection = selected_account(rows)
    wanted_name = target["workspace_name"]
    if selection != (target.get("expected_email"), wanted_name):
        return None
    return {"workspace_kind": target["workspace_kind"], "workspace_name": wanted_name, "account_email": selection[0],
        "control": {"role": "menuitem", "name": wanted_name, "selected": True, "checkmark": "visible_svg"}}


def visible_menu_names(body: str, menu_name: str) -> list[str] | None:
    """Ground a receipt in the same unmodified full accessibility snapshot."""
    menu_indent, names = None, []
    for raw in body.splitlines():
        indent = len(raw.expandtabs(4)) - len(raw.expandtabs(4).lstrip())
        if menu_indent is not None and raw.strip() and indent <= menu_indent:
            return names
        menu_match = re.match(r'^\s*(?:\d+\s+)?(?:-\s+)?menu\s+("(?:[^"\\]|\\.)*")(?:\s+\[[^\]]+\])*\s*:?\s*$', raw)
        if menu_match and json.loads(menu_match.group(1)) == menu_name:
            menu_indent = indent
            continue
        item = re.match(r'^\s*(?:\d+\s+)?(?:-\s+)?menuitem\s+("(?:[^"\\]|\\.)*")', raw)
        if menu_indent is not None and item:
            names.append(json.loads(item.group(1)))
    return names if menu_indent is not None else None
