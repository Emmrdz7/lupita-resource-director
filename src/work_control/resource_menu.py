"""Local interactive selector. No model, provider refresh or terminal input theft."""
from __future__ import annotations

from . import resource_override as overrides
from .config import ConfigError, normalize_project, load_routing, load_usage


def catalog(project):
    project = normalize_project(project)
    from .codex_accounts import expand_routing
    from .resource_balancer import load_resource_config
    from .jev_director import operational_candidates
    from .router import filter_controlled_agy
    from .provider_health import apply_cooldowns
    routing = filter_controlled_agy(apply_cooldowns(expand_routing(load_routing())), refresh=False)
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
    if action == "manual":
        return open_tree(project)
    if action == "tree":
        return resource_report(project)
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
                "state_error": data["state_error"], "cache_only": True, "breakdown": resource_report(project, data=data),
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


def local_usage(project):
    """Measured local assignments/outcomes, never a fictitious model quota."""
    import json, sqlite3
    from contextlib import closing
    from pathlib import Path
    from . import jev_router
    report = {"decisions": 0, "selected": 0, "outcomes": 0, "profiles": {}, "gateway_turns": 0}
    try:
        path = jev_router._state_path().parent / 'director.sqlite'
        if path.is_file():
            with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
                rows = [(r[0],json.loads(r[1])) for r in db.execute('SELECT id,record FROM decisions')]
                outcomes = {r[0]:json.loads(r[1]) for r in db.execute('SELECT decision_id,record FROM outcomes ORDER BY created,rowid')}
            for identity,row in rows:
                if row.get('project') != project: continue
                report['decisions'] += 1
                if row.get('status') != 'selected': continue
                report['selected'] += 1
                count = report['profiles'].setdefault(row['selected_profile'], {'assignments':0,'outcomes':0,'reported_tokens':None})
                count['assignments'] += 1
                outcome = outcomes.get(identity)
                if outcome:
                    report['outcomes'] += 1; count['outcomes'] += 1
                    usage = outcome.get('usage') or {}
                    tokens = usage.get('total_tokens')
                    if type(tokens) is int: count['reported_tokens'] = (count['reported_tokens'] or 0) + tokens
        from .config import config_dir
        for job in (config_dir().parent/'runtime/frontdoor/jobs').glob('*.json'):
            value = json.loads(job.read_text(encoding='utf-8'))
            if value.get('project') == project and value.get('phase') == 'GATEWAY': report['gateway_turns'] += 1
    except (OSError,ValueError,sqlite3.Error,KeyError,ConfigError): report['partial'] = True
    return report


def resource_report(project, data=None):
    data = data or catalog(project)
    try: usage = load_usage()
    except (ConfigError,OSError,ValueError): usage = {}
    measured = local_usage(project); groups = {}
    for row in data['workers']:
        pool = row['pool']; model = row.get('model') or row['profile']
        item = groups.setdefault(pool, {'quota_scope':'shared_pool','remaining_percent':usage.get('pools',{}).get(pool,{}).get('remaining_percent'), 'models':{}})
        item['models'].setdefault(model,[]).append({'profile':row['profile'],'effort':row.get('effort'), 'usage':measured['profiles'].get(row['profile'],{'assignments':0,'outcomes':0,'reported_tokens':None})})
    return {'project':project,'pools':groups,'bridges':{key:{'modes':data.get('advisor_modes',{}).get(key,['chat']),'quota':'not_exposed'} for key in data['advisors']},'observations':measured,'notes':'Cuota por bolsa compartida. Tokens locales solo si reportados; asignación no equivale a ejecución verificada.'}


def decision_trace(project, choices, usage, *, stage, record, advisors=None, selected=None):
    """Auditable inputs and structured outcome; no private reasoning transcript."""
    import sys
    def emit(line): print(line, file=sys.stderr, flush=True)
    if stage == 'catalog':
        emit('JEV [1/3] CATÁLOGO · '+project+' · decisión '+record['decision_id'])
        grouped = {}
        for row in choices: grouped.setdefault((row['pool'],row.get('model','?')),[]).append(row.get('effort','?'))
        for (pool,model),efforts in sorted(grouped.items()):
            percent = usage.get('pools',{}).get(pool,{}).get('remaining_percent')
            emit('  '+pool+' > '+str(model)+' > '+', '.join(sorted(set(str(v) for v in efforts)))+' | bolsa restante '+str(percent if percent is not None else 'no informada')+'% (compartida)')
        for name,value in (advisors or {}).items():
            modes = value.get('supported_modes', ['chat']) if isinstance(value,dict) else ['chat']
            emit('  BRIDGE '+name+' > '+', '.join(modes)+' | cuota web no expuesta')
        emit('JEV [2/3] EVALÚA · capacidad, consumo y margen disponible; modo '+str(record.get('task_mode'))+'; override '+str(record.get('user_override',{}).get('worker')))
        totals=local_usage(project); learning=record.get('shadow_learning',{})
        emit('SHADOW · decisiones totales '+str(totals['decisions'])+' | seleccionadas '+str(totals['selected'])+' | resultados '+str(totals['outcomes'])+' | ejemplos compatibles con esta clase '+str(learning.get('examples','no informado'))+' | mensajes en gateway sin Jev '+str(totals['gateway_turns']))
    elif stage == 'selected':
        emit('JEV [3/3] DECISIÓN · '+selected['pool']+' > '+str(selected.get('model'))+' > '+str(selected.get('effort'))+' | criterio '+str(record.get('reason'))+' | confianza '+str(record.get('confidence'))+' | '+str(record.get('decision_duration_seconds'))+'s')
        bridge=record.get('bridge',{})
        emit('BRIDGE · '+str(selected.get('advisory') or bridge.get('choice') or 'none')+' | modo '+str(selected.get('advisory_mode') or bridge.get('requested_mode') or bridge.get('mode') or 'ninguno'))
        emit('SHADOW · propuesta '+str(record.get('shadow_profile'))+' | coincide '+str(record.get('agrees_with_shadow'))+' | autoridad solo Jev')
    else: emit('JEV [DETENIDO] · decisión '+record['decision_id']+' · '+str(record.get('error','sin selección')))


def open_tree(project):
    import tkinter as tk
    from tkinter import ttk,messagebox
    data=catalog(project); report=resource_report(project,data=data)
    window=tk.Tk();window.title('LupItA /command manual · '+project);window.geometry('1050x650')
    frame=ttk.Frame(window,padding=12);frame.pack(fill='both',expand=True)
    ttk.Label(frame,text='Bolsa → modelo → esfuerzo. Bridges → asesor → modo.',font=('Segoe UI',13,'bold')).pack(anchor='w')
    ttk.Label(frame,text='Elige hojas del árbol; puedes cambiar trabajador y asesor antes de Aplicar.').pack(anchor='w')
    pane=ttk.Frame(frame);pane.pack(fill='both',expand=True,pady=10)
    tree=ttk.Treeview(pane,columns=('quota','calls','tokens'),show='tree headings',selectmode='browse')
    tree.heading('#0',text='Recurso / modelo / esfuerzo');tree.column('#0',width=570)
    for key,label in [('quota','Bolsa restante'),('calls','Asignaciones locales'),('tokens','Tokens reportados')]:tree.heading(key,text=label);tree.column(key,width=130)
    y=ttk.Scrollbar(pane,orient='vertical',command=tree.yview);x=ttk.Scrollbar(pane,orient='horizontal',command=tree.xview)
    tree.configure(yscrollcommand=y.set,xscrollcommand=x.set);tree.grid(row=0,column=0,sticky='nsew');y.grid(row=0,column=1,sticky='ns');x.grid(row=1,column=0,sticky='ew');pane.rowconfigure(0,weight=1);pane.columnconfigure(0,weight=1)
    selection=dict(worker=data['state']['worker'],advisor=data['state']['advisor'],advisor_mode=data['state'].get('advisor_mode','auto')); actions={}
    def insert(parent,text,action=None,values=()):
        key=tree.insert(parent,'end',text=text,values=values,open=True)
        if action:actions[key]=action
        return key
    insert('','Automático · Jev elige trabajador',('worker',{'kind':'auto'}))
    for pool,details in report['pools'].items():
        p=insert('',pool,('worker',{'kind':'pool','value':pool}),values=(str(details['remaining_percent'])+'% compartida','',''))
        for model,variants in sorted(details['models'].items()):
            m=insert(p,model)
            for v in sorted(variants,key=lambda r:['none','low','medium','high','xhigh','max','ultra'].index(r['effort']) if r['effort'] in ['none','low','medium','high','xhigh','max','ultra'] else 99):
                u=v['usage'];insert(m,v['effort'] or 'default',('worker',{'kind':'profile','value':v['profile']}),values=('misma bolsa',u['assignments'],u['reported_tokens'] if u['reported_tokens'] is not None else 'no informado'))
    b=insert('','Bridges · asesoría / investigación')
    insert(b,'Automático · Jev elige asesor',('advisor',('auto','auto')));insert(b,'Sin asesor',('advisor',('none','auto')))
    for advisor,details in report['bridges'].items():
        a=insert(b,advisor)
        for mode in details['modes']:insert(a,mode,('advisor',(advisor,mode)),values=('no expuesta','',''))
    label=ttk.Label(frame,text='Selección: '+overrides.describe(data['state']),wraplength=1000);label.pack(anchor='w')
    def choose(_event):
        picked=tree.selection()
        if not picked or picked[0] not in actions:return
        kind,value=actions[picked[0]]
        if kind=='worker':selection['worker']=value
        else:selection['advisor'],selection['advisor_mode']=value
        label.configure(text='Selección: '+str(selection))
    tree.bind('<<TreeviewSelect>>',choose)
    result={'status':'cancelled','project':project}
    def save(auto=False):
        try:
            value=apply_selection(project,{'kind':'auto'} if auto else selection['worker'],'auto' if auto else selection['advisor'],advisor_mode='auto' if auto else selection['advisor_mode'])
            result.update(status='saved',state=value);window.destroy()
        except Exception as e:messagebox.showerror('No se cambió la selección',str(e),parent=window)
    buttons=ttk.Frame(frame);buttons.pack(fill='x',pady=10)
    ttk.Button(buttons,text='Aplicar selección',command=save).pack(side='left');ttk.Button(buttons,text='Auto · devolver control a Jev',command=lambda:save(True)).pack(side='left',padx=10);ttk.Button(buttons,text='Cancelar',command=window.destroy).pack(side='right')
    window.mainloop();return result
