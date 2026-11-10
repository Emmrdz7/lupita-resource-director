"""Local interactive selector. No model, provider refresh or terminal input theft."""
from __future__ import annotations

from . import resource_override as overrides
from .config import ConfigError, normalize_project, load_routing, load_usage


def catalog(project):
    project = normalize_project(project)
    from .codex_accounts import expand_routing
    from .resource_balancer import load_resource_config
    from .jev_director import operational_candidates
    routing = expand_routing(load_routing())
    usage = load_usage()
    try:
        from .quota_projection import overlay_service_quotas
        usage = overlay_service_quotas(usage, config=load_resource_config() or {})
    except ImportError:
        pass
    rows, seen = [], set()
    for mode, mode_rows in routing.get("modes", {}).items():
        for spec in mode_rows:
            key = spec.get("profile")
            profile = routing.get("profiles", {}).get(key, {})
            if not profile or overrides.retired(profile.get("pool")) or overrides.retired(key):
                continue
            pool = usage.get("pools", {}).get(profile.get("pool"), {})
            candidate = {**profile, "profile": key, "enabled": profile.get("enabled", True),
                "action_supported": bool(set(profile.get("actions", ["ask", "launch"])) & {"ask", "launch"}),
                "status": pool.get("status", "unknown"),
                "availability_confirmed": pool.get("available") is True}
            if key not in seen and operational_candidates([candidate], usage, load_resource_config() or {}, mode):
                rows.append(candidate); seen.add(key)
    try:
        from .bridge_director import advisory_catalog
        advisory = advisory_catalog(project, "plan")
        advisors = advisory.get("advisors", {})
        advisor_modes = advisory.get('advisor_modes', {})
    except ImportError:
        from .master_orchestration import advisory_options
        advisors = advisory_options(project)
        advisor_modes = {advisor: row.get('supported_modes', ['chat']) for advisor, row in advisors.items()}
    advisors = {key: value for key, value in advisors.items() if key in overrides.ADVISORS - {"auto", "none"}}
    state_error = None
    try:
        state = overrides.read(project)
    except ConfigError as exc:
        state, state_error = overrides.automatic(project), str(exc)
    return {"project": project, "workers": sorted(rows, key=lambda row: (row.get("pool", ""), row.get("model", ""), row.get("effort", ""))),
            "advisors": advisors, 'advisor_modes': advisor_modes,
            "state": state, "state_error": state_error, "cache_only": True}


def apply_selection(project, worker, advisor, *, advisor_mode='auto', loader=None):
    # Recheck actual current gates at the click, not only when opening the menu.
    current = (loader or catalog)(project)
    return overrides.write(project, worker, advisor,
        eligible_workers=current["workers"], eligible_advisors=current["advisors"],
        advisor_mode=advisor_mode, eligible_advisor_modes=current.get('advisor_modes', {}))


def open_menu(project):
    data = catalog(project)
    try:
        import tkinter as tk
        from tkinter import ttk, messagebox
        window = tk.Tk()
    except Exception as exc:
        raise ConfigError("No se pudo abrir el selector local; no se cambió el recurso. "
                          "Usa /command status para ver la selección actual.") from exc
    window.title("LupItA /command · " + data["project"])
    window.geometry("880x490")
    window.minsize(680, 470)
    panel = ttk.Frame(window, padding=18); panel.pack(fill="both", expand=True)
    ttk.Label(panel, text="Selecciona el recurso para este proyecto", font=("Segoe UI", 15, "bold")).pack(anchor="w")
    ttk.Label(panel, text="El cambio aplica a las próximas tareas. No reinicia ni cambia la conversación.").pack(anchor="w", pady=(5, 12))
    options = [("Automático · Jev elige", {"kind": "auto"})]
    for pool in sorted({row["pool"] for row in data["workers"]}):
        options.append(("Bolsa · " + pool + " · Jev elige modelo", {"kind": "pool", "value": pool}))
    for row in data["workers"]:
        label = f"{row['pool']} · {row.get('model')} · {row.get('effort')} · {row['profile']}"
        options.append((label, {"kind": "profile", "value": row["profile"]}))
    ttk.Label(panel, text="Trabajador local").pack(anchor="w")
    workers = ttk.Combobox(panel, values=[label for label, _ in options], state="readonly", width=100)
    workers.pack(fill="x", pady=(3, 12))
    initial = next((i for i, (_, value) in enumerate(options) if value == data["state"]["worker"]), None)
    if initial is None:
        options.append(("Selección actual no disponible · " + data["state"]["worker"].get("value", ""), data["state"]["worker"]))
        workers.configure(values=[label for label, _ in options]); initial = len(options)-1
    workers.current(initial)
    advisor_options = ["auto", "none", *sorted(data["advisors"])]
    if data["state"]["advisor"] not in advisor_options:
        advisor_options.append(data["state"]["advisor"])
    ttk.Label(panel, text="Asesor Bridge · investiga/aconseja, no ejecuta cambios locales").pack(anchor="w")
    advisors = ttk.Combobox(panel, values=advisor_options, state="readonly")
    advisors.pack(fill="x", pady=(3, 12)); advisors.set(data["state"]["advisor"])
    ttk.Label(panel, text='Modo del asesor · debe verificarse en la página antes del envío').pack(anchor='w')
    mode_selector = ttk.Combobox(panel, state='readonly')
    mode_selector.pack(fill='x', pady=(3, 12))
    def update_modes(_event=None):
        eligible = data.get('advisor_modes', {}).get(advisors.get(), ['chat']) if advisors.get() not in {'auto','none'} else []
        options = ['auto', *[m for m in eligible if m in {'chat','pro','deep-research'}]]
        if _event is None and mode_selector.get() not in options:
            options.append(mode_selector.get())  # Keep an unavailable saved mode visible; applying must fail.
        mode_selector.configure(values=options)
        if mode_selector.get() not in options:
            mode_selector.set('auto')
    mode_selector.set(data['state'].get('advisor_mode','auto')); update_modes()
    advisors.bind('<<ComboboxSelected>>', update_modes)
    status = tk.StringVar(value=data.get('state_error') or overrides.describe(data["state"]))
    ttk.Label(panel, textvariable=status, wraplength=810).pack(anchor="w", pady=10)
    ttk.Label(panel, text="Datos de caché; disponibilidad y cuotas se vuelven a validar al ejecutar.\nNo activa cuentas retiradas, permisos ni recursos agotados.", wraplength=810).pack(anchor="w")
    result = {"status": "cancelled", "project": project}
    def save(auto=False):
        try:
            value = apply_selection(project, {"kind": "auto"} if auto else options[workers.current()][1],
                                    "auto" if auto else advisors.get(), advisor_mode='auto' if auto else mode_selector.get())
            result.update(status="saved", state=value)
            print(overrides.describe(value), flush=True)
            window.destroy()
        except Exception as exc:
            messagebox.showerror("No se cambió la selección", str(exc), parent=window)
    buttons = ttk.Frame(panel); buttons.pack(fill="x", pady=18)
    ttk.Button(buttons, text="Aplicar selección", command=save).pack(side="left")
    ttk.Button(buttons, text="Volver todo a Auto", command=lambda: save(True)).pack(side="left", padx=10)
    ttk.Button(buttons, text="Cancelar", command=window.destroy).pack(side="right")
    window.mainloop()
    return result


def command(project, action="menu"):
    project = normalize_project(project)
    if action == "status":
        return {"project": project, "state": overrides.read(project), "cache_only": True}
    if action == "menu":
        return open_menu(project)
    data = catalog(project)
    if action == "list":
        options = [{"option": "auto", "label": "Auto · Jev elige trabajador y asesor"},
                   {"option": "worker:auto", "label": "Auto · Jev elige trabajador"},
                   {"option": "bridge:auto", "label": "Auto · Jev elige asesor"},
                   {"option": "bridge:none", "label": "Sin asesor Bridge"}]
        options += [{"option": "pool:" + pool, "label": pool + " · Jev elige modelo"}
                    for pool in sorted({row["pool"] for row in data["workers"]})]
        options += [{"option": "model:" + row["profile"],
                     "label": f"{row['pool']} · {row.get('model')} · {row.get('effort')}"}
                    for row in data["workers"]]
        options += [{"option": "bridge:" + advisor, "label": advisor} for advisor in sorted(data["advisors"])]
        options += [{'option': 'bridge:' + advisor + '/' + mode, 'label': advisor + ' · ' + mode}
                    for advisor in sorted(data['advisors'])
                    for mode in data.get('advisor_modes', {}).get(advisor, ['chat'])
                    if mode in {'chat','pro','deep-research'}]
        return {"project": project, "options": options, "state": data["state"],
                "state_error": data["state_error"], "cache_only": True,
                "instruction": "Usa /command <option> con el identificador completo; no números cambiantes."}
    if data["state_error"] and action != "auto":
        raise ConfigError(data["state_error"])
    worker, advisor = data["state"]["worker"], data["state"]["advisor"]
    advisor_mode = data['state'].get('advisor_mode','auto')
    if action == "auto":
        worker, advisor = {"kind": "auto"}, "auto"
        advisor_mode = 'auto'
    elif action == "worker:auto":
        worker = {"kind": "auto"}
    elif action.startswith("pool:"):
        worker = {"kind": "pool", "value": action[5:]}
    elif action.startswith("model:"):
        worker = {"kind": "profile", "value": action[6:]}
    elif action.startswith("bridge:"):
        pieces = action[7:].split('/')
        if len(pieces) > 2:
            raise ConfigError('Use the exact Bridge option listed by /command list')
        advisor = pieces[0]
        advisor_mode = pieces[1] if len(pieces) == 2 else 'auto'
    else:
        raise ConfigError("Usa /command list, status, auto o un identificador exacto de la lista")
    value = apply_selection(project, worker, advisor, advisor_mode=advisor_mode)
    return {"project": project, "status": "saved", "state": value, "display": overrides.describe(value)}
