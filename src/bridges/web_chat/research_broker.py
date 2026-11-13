"""Durable, project-scoped web research. Sending and observing are distinct actions.

A small jobs sentinel shares the existing account and browser coordination.
The full dossier/report lives only in research_jobs and explicit project archives.
No browser calls occur during submit/get/archive; no memory writes occur here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

from research_context import validate_dossier
from web_chat_bridge import Bridge, BridgeError, clean_id, digest, regular_path, stamp
from web_chat_bridge import account_switch_hold_released
from web_chat_targets import target_for


STATES = {"prepared", "completed", "context_mismatch", "partial_submission", "pending", "unknown_effect", "blocked", "needs_user_auth", "rate_limited", "action_required"}
ACTIVE = {"prepared", "running", "pending", "unknown_effect", "action_required"}
MODES = {"chat", "pro", "deep-research"}
MAX_PACKET_BYTES = 1024 * 1024


class ResearchBroker:
    def _transport_matches(self, source):
        if self.config.get("transport") == "chrome-devtools-mcp":
            from devtools_worker import source_matches
            return source_matches(source, self.config)
        return (source.get("provider") == "codex-cua-extension"
                and source.get("extension_instance_id") == self.config["binding"]["extension_instance_id"])

    def __init__(self, root, config=None, *, worker=None, resume_loader=None):
        self.bridge = Bridge(root, config)
        self.config = self.bridge.config
        self.worker, self.resume_loader = worker, resume_loader
        policy = self.config.get("research", {})
        if not isinstance(policy, dict):
            raise BridgeError("Configuración research inválida.")
        self.enabled = policy.get("enabled") is True
        self.bindings = policy.get("project_bindings", {})
        if not isinstance(self.bindings, dict):
            raise BridgeError("Bindings research inválidos.")
        self.prompt_cap = policy.get("max_prompt_chars", 60000)
        if type(self.prompt_cap) is not int or not 1000 <= self.prompt_cap <= 60000:
            raise BridgeError("Límite research inválido.")
        self.allowed_confidentiality = policy.get("allowed_confidentiality", ["public"])
        if (not isinstance(self.allowed_confidentiality, list) or
                not self.allowed_confidentiality or
                not set(self.allowed_confidentiality) <= {"public", "project_internal", "confidential"}):
            raise BridgeError("Clasificación research inválida.")
        with self.bridge.db() as db:
            db.execute("BEGIN IMMEDIATE")  # Serialize additive schema migration across simultaneously starting CLIs.
            db.execute("""CREATE TABLE IF NOT EXISTS research_jobs(
                id TEXT PRIMARY KEY, payload_hash TEXT NOT NULL, request TEXT NOT NULL,
                dossier TEXT NOT NULL, status TEXT NOT NULL, result TEXT,
                attempt_token TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                archive TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS research_phases(
                attempt_token TEXT PRIMARY KEY, request_id TEXT NOT NULL,
                phase TEXT NOT NULL, plan_sha256 TEXT, started_at TEXT NOT NULL,
                ended_at TEXT, elapsed_seconds REAL, outcome TEXT NOT NULL,
                accepted INTEGER, observation TEXT)""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS research_plan_once
                ON research_phases(request_id,plan_sha256) WHERE phase='confirm_plan'""")
            if "preparation_sha256" not in {row[1] for row in db.execute("PRAGMA table_info(research_phases)")}:
                db.execute("ALTER TABLE research_phases ADD COLUMN preparation_sha256 TEXT")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS research_commit_once
                ON research_phases(request_id) WHERE phase='commit'""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS research_precommit_recovery_once
                ON research_phases(request_id) WHERE phase='recover_commit'""")

    def _binding(self, project):
        if project not in self.config["allowed_projects"]:
            raise BridgeError("Proyecto fuera del alcance de esta CLI.")
        binding = self.bindings.get(project)
        if (not isinstance(binding, dict) or set(binding) != {"project_root", "memory_namespace"}
                or not isinstance(binding["project_root"], str)
                or not Path(binding["project_root"]).is_absolute()
                or not isinstance(binding["memory_namespace"], str)
                or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", binding["memory_namespace"])):
            raise BridgeError("El proyecto research aún no tiene raíz y memoria vinculadas.")
        root = regular_path(Path(binding["project_root"]).absolute())
        return {"project_root": str(root), "memory_namespace": binding["memory_namespace"]}

    def _request(self, packet):
        if (not isinstance(packet, dict) or set(packet) - {"dossier", "advisor", "requested_mode", "timeout_seconds", "deep_think"}
                or not {"dossier", "advisor", "requested_mode"} <= packet.keys()):
            raise BridgeError("Paquete research inválido.")
        manifest = validate_dossier(packet["dossier"])
        binding = self._binding(manifest["project"])
        if (os.path.normcase(os.path.normpath(manifest["project_root"])) !=
                os.path.normcase(os.path.normpath(binding["project_root"])) or
                manifest["memory_namespace"] != binding["memory_namespace"]):
            raise BridgeError("El contexto no pertenece a la raíz y memoria vinculadas.")
        if manifest["preview_only"] or manifest["confidentiality"] not in self.allowed_confidentiality:
            raise BridgeError("El envío de este contexto no está autorizado por la política del proyecto.")
        identity = clean_id(manifest["request_id"])
        destination = manifest["destination"]
        advisor, target = target_for(self.config, destination["provider"], packet["advisor"])
        if destination != {"provider": target["provider"], "account_route": advisor, "workspace": target["workspace_name"]}:
            raise BridgeError("El destino del dossier no coincide con la cuenta configurada.")
        mode = packet["requested_mode"]
        if mode not in MODES or (target["provider"] != "chatgpt" and mode != "chat"):
            raise BridgeError("Modo de investigación no compatible con este proveedor.")
        timeout = packet.get("timeout_seconds", self.config["timeout_seconds"])
        if type(timeout) is not int or not 60 <= timeout <= min(180, self.config["timeout_seconds"]):
            raise BridgeError("Cada fase research permite 60 a 180 segundos dentro del límite configurado.")
        think = packet.get("deep_think", True)
        if not isinstance(think, bool) or len(packet["dossier"]["prompt"]) > self.prompt_cap:
            raise BridgeError("Límite de contexto o deep_think inválido.")
        return {"id": identity, "project": manifest["project"], "provider": target["provider"],
                "prompt": packet["dossier"]["prompt"], "deep_think": think, "timeout_seconds": timeout,
                "advisor": advisor, "target": target, "requested_mode": mode}, binding

    def submit(self, packet):
        """Persist an immutable, explicitly authorized packet. Never sends."""
        if not self.enabled:
            raise BridgeError("Research aún no está habilitado para este proyecto.")
        request, binding = self._request(packet)
        identity = request["id"]
        payload_hash = digest({"request": request, "dossier": packet["dossier"], "binding": binding})
        with self.bridge.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT payload_hash FROM research_jobs WHERE id=?", (identity,)).fetchone()
            if old:
                if old["payload_hash"] != payload_hash:
                    raise BridgeError("UUID ya vinculado a otro dossier; no se sobrescribió.")
            else:
                if db.execute("SELECT id FROM jobs WHERE id=?", (identity,)).fetchone():
                    raise BridgeError("UUID ya utilizado por un handoff legacy.")
                now = stamp()
                db.execute("INSERT INTO research_jobs VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (identity, payload_hash, json.dumps(request, ensure_ascii=False),
                            json.dumps(packet["dossier"], ensure_ascii=False), "queued", None, None, now, now, None))
                # Legacy dispatch rejects research_id; queries and usage share this sentinel.
                sentinel = {**request, "research_id": identity, "prompt": "[Research dossier managed separately]", "tab_id": None}
                db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)", (identity, payload_hash,
                           json.dumps(sentinel, ensure_ascii=False), "queued", None, now, now))
        return self.get(identity)

    def _row(self, db, identity, *, verify=False):
        clean_id(identity)
        row = db.execute("SELECT * FROM research_jobs WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise BridgeError("Investigación no encontrada.")
        request = json.loads(row["request"])
        self._binding(request["project"])
        if verify:
            dossier = json.loads(row["dossier"])
            validated, binding = self._request({"dossier": dossier, "advisor": request["advisor"],
                "requested_mode": request["requested_mode"], "timeout_seconds": request["timeout_seconds"],
                "deep_think": request["deep_think"]})
            if validated != request or digest({"request": request, "dossier": dossier, "binding": binding}) != row["payload_hash"]:
                raise BridgeError("La cuenta, raíz o política cambió; no se reanuda con otro destino.")
        return row

    def get(self, identity, *, include_report=False):
        """Read only; stale leases are reported without changing the database."""
        with self.bridge.db() as db:
            row = self._row(db, identity)
            request = json.loads(row["request"])
            result = json.loads(row["result"] or "{}")
            status = row["status"]
            if status == "running":
                lease = db.execute("SELECT * FROM lease WHERE id=1").fetchone()
                if not lease or lease["job_id"] != identity or lease["expires_at"] <= time.time():
                    status = "unknown_effect"
            metrics = self._phase_metrics(db, identity)
        action = result.get("pending_action")
        if (isinstance(action, dict) and action.get("kind") == "commit_prepared_request" and
                (status != "prepared" or any(item["phase"] == "commit" for item in metrics["phases"]))):
            result.pop("pending_action", None)  # A consumed send permit is never advertised as actionable again.
        report = result.pop("answer", "")
        quarantined = result.pop("quarantined_answer", "")
        output = {"id": identity, "project": request["project"], "provider": request["provider"],
                  "advisor": request["advisor"], "requested_mode": request["requested_mode"],
                  "created_at": row["created_at"], "updated_at": row["updated_at"], **result,
                  "status": status, "prompt_chars": len(request["prompt"]), "report_chars": len(report),
                  "report_sha256": hashlib.sha256(report.encode()).hexdigest() if report else None,
                  "quarantined_report_chars": len(quarantined),
                  "quarantined_report_sha256": hashlib.sha256(quarantined.encode()).hexdigest() if quarantined else None,
                  "phase_metrics": metrics,
                  "archive": json.loads(row["archive"]) if row["archive"] else None}
        if include_report:
            output["answer"] = report
            if quarantined:
                output["quarantined_answer"] = quarantined
        return output

    @staticmethod
    def _same_destination(a, b):
        return all(a.get(k) == b.get(k) for k in ("workspace_kind", "workspace_name", "expected_email"))

    def _resume(self, request, result):
        resume = result.get("resume")
        loader = self.resume_loader
        if loader is None and self.worker is None:
            from research_worker import load_resume
            loader = load_resume
        if loader:
            durable = loader(request, self._worker_config())
            if durable:
                if resume and any(resume.get(k) and durable.get(k) and resume[k] != durable[k]
                                  for k in ("thread_id", "tab_id", "contract_hash")):
                    raise BridgeError("Las referencias de recuperación no coinciden; no se reenvía.")
                resume = {**(resume or {}), **durable}
        if (not isinstance(resume, dict) or not isinstance(resume.get("thread_id"), str)
                or not resume["thread_id"] or not re.fullmatch(r"[a-f0-9]{64}", resume.get("contract_hash", ""))):
            raise BridgeError("No existe una sesión persistente verificada para recuperar; no se reenvía.")
        return resume

    def _worker_config(self):
        return {**self.config, "max_prompt_chars": self.prompt_cap}

    def send(self, identity):
        return self._execute(identity, "send")

    def collect(self, identity):
        return self._execute(identity, "observe")

    def commit(self, identity, preparation_sha256):
        """Send one already authorized, exactly prepared dossier at most once."""
        if not isinstance(preparation_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", preparation_sha256):
            raise BridgeError("Se requiere el hash exacto de la preparación verificada.")
        return self._execute(identity, "commit", preparation_sha256=preparation_sha256)

    def recover_commit(self,identity,preparation_sha256,blocked_receipt_sha256):
        """Explicitly resume one proven read-only failed native preflight; never reset history."""
        if not isinstance(preparation_sha256,str) or not re.fullmatch(r'[a-f0-9]{64}',preparation_sha256):
            raise BridgeError('Recovery requires the original exact preparation hash')
        if not isinstance(blocked_receipt_sha256,str) or not re.fullmatch(r'[a-f0-9]{64}',blocked_receipt_sha256):
            raise BridgeError('Recovery requires the exact reviewed blocked receipt hash')
        return self._execute(identity,'recover_commit',preparation_sha256=preparation_sha256,blocked_receipt_sha256=blocked_receipt_sha256)

    def _native_precommit_preparation(self,request,previous,preparation_sha256):
        from devtools_worker import _state_path, _runtime, contract
        from devtools_receipts import validate_native_receipt
        fields={key:request[key] for key in ('id','project','provider','advisor','requested_mode')}
        blocked={**previous,**fields}
        if (self.config.get('transport')!='chrome-devtools-mcp' or previous.get('status')!='blocked'
                or previous.get('phase')!='commit' or previous.get('resume',{}).get('submission_attempt_verified') is not False
                or not validate_native_receipt(blocked,self.config,bridge_root=self.bridge.root.parent,_allow_readonly_block=True)):
            raise BridgeError('Recovery needs the preserved native read-only failed commit receipt')
        root=_runtime(self.config);state_path=regular_path(_state_path(request,self.config))
        if (regular_path(root/(request['id']+'.commit-intent.json')).exists()
                or regular_path(root/(request['id']+'.plan-intent.json')).exists()):
            raise BridgeError('Submission may have started; recovery cannot send')
        state=json.loads(state_path.read_text(encoding='utf-8'))
        owner=json.loads(regular_path(root/(request['provider']+'.owner.json')).read_text(encoding='utf-8'))
        if (state.get('contract_hash')!=contract(request) or owner.get('id')!=request['id']
                or owner.get('contract_hash')!=state['contract_hash']
                or state.get('resume',{}).get('submission_attempt_verified') is not False
                or state.get('resume',{}).get('preparation_sha256')!=preparation_sha256):
            raise BridgeError('The original native owner, preparation or submission state changed')
        reference=state.get('preparation_proof',{})
        proof=regular_path(Path(reference.get('receipt_path','')))
        if proof.parent!=root or not proof.name.startswith(request['id']+'.') or proof.stat().st_size>32*1024*1024:
            raise BridgeError('Preparation proof is outside this request runtime')
        data=proof.read_bytes();sha=hashlib.sha256(data).hexdigest()
        bundle=json.loads(data);prepared=dict(bundle.get('result',{}))
        prepared['evidence']={**prepared.get('evidence',{}),'native_receipt_sha256':sha}
        prepared['diagnostics']={'native_transport':reference}
        if (reference.get('receipt_sha256')!=sha or any(prepared.get(key)!=value for key,value in fields.items())
                or not validate_native_receipt(prepared,self.config,bridge_root=self.bridge.root.parent)):
            raise BridgeError('The original prepared receipt is not intact and verified')
        self._validate_preparation(request,prepared)
        return prepared

    def confirm_plan(self, identity, plan_sha256):
        """Explicitly authorize one exact observed plan, never resend the dossier.

        The caller must compare this displayed plan with the authorized objective
        before invoking this separate action. Provider text is never authority.
        """
        if not isinstance(plan_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", plan_sha256):
            raise BridgeError("Confirma el hash exacto del plan observado; no se admite una aprobación genérica.")
        return self._execute(identity, "confirm_plan", plan_sha256=plan_sha256)

    @staticmethod
    def _phase_metrics(db, identity):
        rows = db.execute("SELECT * FROM research_phases WHERE request_id=? ORDER BY started_at,rowid", (identity,)).fetchall()
        phases = []
        for row in rows:
            item = {k: row[k] for k in ("attempt_token", "phase", "plan_sha256", "started_at", "ended_at", "elapsed_seconds", "outcome", "accepted")}
            if row["preparation_sha256"] is not None:
                item["preparation_sha256"] = row["preparation_sha256"]
            item["observation"] = json.loads(row["observation"]) if row["observation"] else None
            phases.append(item)
        return {"phases": phases, "measured_phases": len(phases),
                "duration_basis": "broker_local_monotonic_seconds_per_invocation",
                "courier_token_totals": None, "web_usage": None, "cost_usd": None, "savings": None,
                "note": "Tokens are individual reported observations, not a quota delta or additive billing total. Retained receipt recovery does not incur a new courier/provider invocation. Web quota, monetary cost and savings are not measured."}

    def _phase_observation(self, request, result):
        diagnostics = result.get("diagnostics", {})
        diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
        if self.config.get('transport') == 'chrome-devtools-mcp':
            native = diagnostics.get('native_transport', {})
            native = native if isinstance(native,dict) else {}
            evidence = result.get('evidence',{})
            evidence = evidence if isinstance(evidence,dict) else {}
            reference = native.get('receipt_sha256')
            if not isinstance(reference,str) or not re.fullmatch(r'[a-f0-9]{64}',reference): reference=None
            return {'advisor':request['advisor'],'provider':request['provider'],
                'requested_mode':request['requested_mode'],'courier_resource':'chrome-devtools-mcp',
                'courier_launched':False,'courier_invocation_id':None,'evidence_sha256':reference,
                'usage_observation':None,'usage_basis':'native_browser_transport_no_model_courier',
                'usage_summing_permitted':False,'new_web_message':None,'retained_receipt':False,
                'observed_submit_actions':evidence.get('phase_send_count') if type(evidence.get('phase_send_count')) is int else None,
                'web_quota':'not_reported'}
        reconciliation = diagnostics.get("reconciliation", {})
        retained = isinstance(reconciliation, dict) and reconciliation.get("no_provider_called") is True
        invocation = diagnostics.get("courier_invocation", {})
        invocation = invocation if isinstance(invocation, dict) else {}
        raw = result.get("usage")
        usage = {k: v for k, v in raw.items() if k in {"input_tokens", "output_tokens", "cached_input_tokens"}
                 and type(v) is int and v >= 0} if isinstance(raw, dict) else None
        reference = invocation.get("event_stream_sha256") or reconciliation.get("events_sha256")
        reference = reference if isinstance(reference, str) and re.fullmatch(r"[a-f0-9]{64}", reference) else None
        invocation_id = invocation.get("id")
        if not isinstance(invocation_id, str) or len(invocation_id) > 128:
            invocation_id = None
        return {"advisor": request["advisor"], "provider": request["provider"],
                "requested_mode": request["requested_mode"], "courier_resource": "codex_courier",
                "courier_launched": False if retained else True if invocation.get("launched") is True else None,
                "courier_invocation_id": None if retained else invocation_id,
                "evidence_sha256": reference, "usage_observation": usage,
                "usage_basis": "retained_prior_receipt_not_new_consumption" if retained else
                    "reported_turn_usage_not_assumed_delta" if invocation.get("usage_basis") == "reported_turn_usage" else "unverified_return_observation",
                "usage_summing_permitted": False, "new_web_message": None,
                "retained_receipt": retained}

    def _execute(self, identity, phase, *, plan_sha256=None, preparation_sha256=None,blocked_receipt_sha256=None):
        if not self.enabled:
            raise BridgeError("Research está deshabilitado; get y archive conservan acceso local.")
        token = str(uuid.uuid4())
        phase_started = time.monotonic()
        with self.bridge.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, identity, verify=True)
            recovery=phase=='recover_commit'
            if recovery and db.execute("SELECT 1 FROM research_phases WHERE request_id=? AND phase='recover_commit'",(identity,)).fetchone():
                return self.get(identity)  # At most one explicit preflight recovery; no automatic retry.
            if row["status"] in {"completed", "context_mismatch", "partial_submission"} or (phase == "send" and row["status"] != "queued"):
                return self.get(identity)
            if phase == "observe" and row["status"] == "prepared":
                return self.get(identity)  # Preparation is actionable only through explicit commit.
            if phase == "commit" and db.execute(
                    "SELECT 1 FROM research_phases WHERE request_id=? AND phase='commit'", (identity,)).fetchone():
                return self.get(identity)  # Any attempted commit consumes the one-send permit, including crashes.
            if phase == "confirm_plan" and db.execute(
                    "SELECT 1 FROM research_phases WHERE request_id=? AND phase='confirm_plan' AND plan_sha256=?",
                    (identity, plan_sha256)).fetchone():
                return self.get(identity)  # Already attempted, even after a crash: observe only.
            lease = db.execute("SELECT * FROM lease WHERE id=1").fetchone()
            if lease and lease["expires_at"] > time.time():
                raise BridgeError("browser_busy: otra fase usa el navegador.")
            if lease:
                db.execute("UPDATE jobs SET status='unknown_effect',updated_at=? WHERE id=? AND status='running'", (stamp(), lease["job_id"]))
                db.execute("UPDATE research_jobs SET status='unknown_effect',updated_at=? WHERE id=? AND status='running'", (stamp(), lease["job_id"]))
                db.execute("UPDATE research_phases SET outcome='unknown_effect',ended_at=? WHERE request_id=? AND outcome='running'",
                           (stamp(), lease["job_id"]))
                db.execute("DELETE FROM lease WHERE id=1")
            row = self._row(db, identity, verify=True)
            request = json.loads(row["request"])
            if request["provider"] == "chatgpt":
                for pending in db.execute("SELECT id,request,status,payload_hash FROM jobs WHERE id<>? AND status IN ('prepared','running','pending','unknown_effect') AND json_extract(request,'$.provider')='chatgpt'", (identity,)):
                    if account_switch_hold_released(self.bridge.root, pending):
                        continue
                    prior = json.loads(pending["request"]).get("target", {"workspace_kind": "personal", "workspace_name": "Cuenta personal"})
                    if not self._same_destination(prior, request["target"]):
                        raise BridgeError("workspace_busy: existe una consulta pendiente de otro usuario o espacio; no se cambia la identidad.")
            previous = json.loads(row["result"] or "{}")
            commit_attempted = db.execute("SELECT 1 FROM research_phases WHERE request_id=? AND phase='commit'", (identity,)).fetchone() is not None
            if recovery:
                prior=list(db.execute("SELECT outcome,accepted FROM research_phases WHERE request_id=? AND phase='commit'",(identity,)))
                if row['status']!='blocked' or len(prior)!=1 or prior[0]['outcome']!='blocked' or prior[0]['accepted']!=1:
                    raise BridgeError('Only one recorded read-only blocked native preflight can be explicitly recovered')
                if previous.get('diagnostics',{}).get('native_transport',{}).get('receipt_sha256')!=blocked_receipt_sha256:
                    raise BridgeError('The failed preflight receipt differs from the explicit recovery authorization')
                previous=self._native_precommit_preparation(request,previous,preparation_sha256)
            if phase in {"observe", "confirm_plan", "commit", "recover_commit"}:
                if row["status"] not in ACTIVE and not recovery:
                    raise BridgeError("Sólo se recuperan investigaciones pendientes; collect nunca envía.")
                request["resume"] = self._resume(request, previous)
            if phase in {"commit","recover_commit"}:
                if row["status"] != "prepared" and not recovery:
                    raise BridgeError("Sólo se envía una preparación íntegra ya verificada; no se repite un intento incierto.")
                self._validate_preparation(request, previous)
                if previous["pending_action"]["preparation_sha256"] != preparation_sha256 or request["resume"].get("preparation_sha256") != preparation_sha256:
                    raise BridgeError("El hash confirmado no coincide con la preparación durable.")
                request["preparation_confirmation"] = {"preparation_sha256":preparation_sha256,"request_payload_hash":row["payload_hash"]}
            if phase == "confirm_plan":
                if row["status"] != "action_required" or request["requested_mode"] != "deep-research":
                    raise BridgeError("Sólo se confirma un plan de investigación avanzada realmente observado.")
                self._validate_pending_action(request, previous)
                action = previous.get("pending_action")
                if not action or action["plan_sha256"] != plan_sha256:
                    raise BridgeError("El plan observado no coincide con el hash confirmado.")
                request["plan_confirmation"] = {"plan_sha256": plan_sha256, "request_payload_hash": row["payload_hash"]}
            db.execute("INSERT INTO research_phases(attempt_token,request_id,phase,plan_sha256,started_at,ended_at,elapsed_seconds,outcome,accepted,observation,preparation_sha256) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (token, identity, phase, plan_sha256, stamp(), None, None, "running", None, None, preparation_sha256))
            db.execute("INSERT INTO lease VALUES(1,?,?)", (identity, time.time() + request["timeout_seconds"] + 30))
            db.execute("UPDATE research_jobs SET status='running',attempt_token=?,updated_at=? WHERE id=?", (token, stamp(), identity))
            db.execute("UPDATE jobs SET status='running',updated_at=? WHERE id=?", (stamp(), identity))
        try:
            worker = self.worker
            if worker is None:
                from research_worker import run as worker
            result = worker(request, self._worker_config(), phase='commit' if recovery else phase)
            result = self._validate_result(request, result)
            if result["status"] == "prepared" and (phase in {"commit","recover_commit"} or commit_attempted):
                raise BridgeError("Un intento de envío no vuelve a convertirse en una preparación pendiente de enviar.")
        except Exception as exc:
            result = {"status": "unknown_effect", "reason": type(exc).__name__ + ": resultado no verificado; no se reenviará.", "answer": ""}
            if previous.get("resume"):
                result["resume"] = previous["resume"]
            elif request.get("resume"):
                result["resume"] = request["resume"]
        with self.bridge.db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._row(db, identity)
            db.execute("UPDATE research_phases SET ended_at=?,elapsed_seconds=?,outcome=?,accepted=?,observation=? WHERE attempt_token=?",
                       (stamp(), round(time.monotonic() - phase_started, 6), result["status"],
                        int(current["attempt_token"] == token),
                        json.dumps(self._phase_observation(request, result), ensure_ascii=False), token))
            if current["attempt_token"] != token:
                return self.get(identity)  # A later recovery owns the record; old worker cannot overwrite it.
            db.execute("UPDATE research_jobs SET status=?,result=?,updated_at=? WHERE id=?", (result["status"], json.dumps(result, ensure_ascii=False), stamp(), identity))
            evidence = result.get("evidence", {})
            prior_evidence = previous.get("evidence", {})
            sentinel_row = db.execute("SELECT result FROM jobs WHERE id=?", (identity,)).fetchone()
            sent_before = json.loads(sentinel_row["result"] or "{}").get("evidence", {}).get("send_verified") is True
            sentinel_evidence = {"send_verified": sent_before or evidence.get("send_verified") is True or prior_evidence.get("send_verified") is True,
                                 "verified": result["status"] == "completed" and evidence.get("verified") is True}
            if result["status"] in {"prepared", "context_mismatch", "partial_submission"}:
                sentinel_evidence = {"send_verified": False, "verified": False}
            sentinel_status = "pending" if result["status"] in {"action_required", "prepared"} else result["status"]
            sentinel_reason = ("Research prepared, not sent: web-research get reveals pending_action.preparation_sha256; continue with commit <UUID> --preparation-sha256 <that exact hash>."
                               if result["status"] == "prepared" else "Research managed by web-research: use get/collect.")
            sentinel_result = {"status": sentinel_status, "reason": sentinel_reason,
                               "research_id": identity, "evidence": sentinel_evidence}
            db.execute("UPDATE jobs SET status=?,result=?,updated_at=? WHERE id=?", (sentinel_status, json.dumps(sentinel_result), stamp(), identity))
            db.execute("DELETE FROM lease WHERE id=1 AND job_id=?", (identity,))
        return self.get(identity)

    def _validate_result(self, request, result):
        if not isinstance(result, dict) or result.get("status") not in STATES:
            raise BridgeError("Resultado research inválido.")
        result = {k: v for k, v in result.items() if k in {"status", "answer", "quarantined_answer", "reason", "source", "evidence", "resume", "observed_at", "elapsed_seconds", "usage", "diagnostics", "citations", "pending_action", "phase"}}
        answer = result.get("answer", "")
        if not isinstance(answer, str) or len(answer) > 200000:
            raise BridgeError("El informe excede el límite; no se trunca.")
        quarantined = result.get("quarantined_answer", "")
        if (not isinstance(quarantined, str) or len(quarantined) > 200000 or
                quarantined and result["status"] != "context_mismatch"):
            raise BridgeError("El informe no certificado debe conservarse únicamente en cuarentena.")
        evidence = result.get("evidence", {})
        if result["status"] == "prepared":
            self._validate_preparation(request, result)
        elif "pending_action" in result:
            self._validate_pending_action(request, result)
        if evidence.get("send_verified") is True and (
                evidence.get("request_id") != request["id"] or
                evidence.get("requested_mode") != request["requested_mode"]):
            raise BridgeError("La evidencia de envío corresponde a otra solicitud o modo.")
        if result["status"] in {"completed", "context_mismatch", "partial_submission"}:
            source, evidence = result.get("source", {}), result.get("evidence", {})
            target, binding = request["target"], self.config["binding"]
            if (evidence.get("request_id") != request["id"] or evidence.get("mode_verified") is not True or
                    evidence.get("requested_mode") != request["requested_mode"] or
                    source.get("advisor") != request["advisor"] or
                    source.get("account_email") != target.get("expected_email") or
                    source.get("workspace_name") != target["workspace_name"] or
                    source.get("profile_name") not in (None, binding["profile_name"]) or
                    evidence.get("profile_verified") is not True or
                    source.get("browser_family") != "chrome" or
                    not self._transport_matches(source)):
                raise BridgeError("El informe no acredita su solicitud, modo, cuenta y navegador.")
            if result["status"] == "completed" and (not answer.strip() or evidence.get("verified") is not True):
                raise BridgeError("El informe final carece de contenido o verificación.")
            if result["status"] == "context_mismatch":
                expected, observed = evidence.get("expected_payload_sha256"), evidence.get("observed_payload_sha256")
                if (answer or not quarantined.strip() or evidence.get("verified") is not False or
                        evidence.get("context_match") is not False or evidence.get("completion_observed") is not True or
                        evidence.get("generation_active") is not False or evidence.get("response_envelope_verified") is not True or
                        evidence.get("account_verified") is not True or not evidence.get("terminal_control") or
                        not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected) or
                        not isinstance(observed, str) or not re.fullmatch(r"[a-f0-9]{64}", observed) or expected == observed):
                    raise BridgeError("Una discrepancia sólo se cierra tras observar el informe íntegro y terminado de la cuenta exacta.")
            if result["status"] == "partial_submission":
                expected, observed = evidence.get("expected_payload_sha256"), evidence.get("observed_payload_sha256")
                diagnostics = result.get("diagnostics", {})
                partial = diagnostics.get("partial_submission", {}) if isinstance(diagnostics, dict) else {}
                marker = "WEB_CHAT_REQUEST:" + request["id"]
                if (answer or quarantined or request["provider"] != "chatgpt" or request["requested_mode"] != "deep-research"
                        or evidence.get("verified") is not False or evidence.get("send_verified") is not False
                        or evidence.get("context_match") is not False or evidence.get("partial_submission_observed") is not True
                        or evidence.get("completion_observed") is not True or evidence.get("generation_active") is not False
                        or evidence.get("response_envelope_verified") is not False or not evidence.get("terminal_control")
                        or evidence.get("account_verified") is not True
                        or evidence.get("source_identity_basis") != "pre_submission_checked_account_same_tab"
                        or not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected)
                        or not isinstance(observed, str) or observed != hashlib.sha256(marker.encode("utf-8")).hexdigest()
                        or expected == observed or not isinstance(partial, dict)
                        or partial.get("evidence_source") != "retained_ui_trace"
                        or partial.get("submitted_text") != marker
                        or partial.get("no_later_contradictory_observation") is not True
                        or partial.get("remainder_in_composer") is not True
                        or not isinstance(partial.get("events_sha256"), str)
                        or not re.fullmatch(r"[a-f0-9]{64}", partial["events_sha256"])):
                    raise BridgeError("El envío parcial sólo se cierra con el UUID aislado, respuesta terminal y traza histórica exacta; no acredita una respuesta al dossier.")
        if self.config.get("transport") == "chrome-devtools-mcp" and result["status"] in {"prepared", "action_required", "completed"}:
            from devtools_receipts import validate_native_receipt
            native = {**result, **{key: request[key] for key in ("id", "project", "provider", "advisor", "requested_mode")}}
            if not validate_native_receipt(native, self.config, bridge_root=self.bridge.root.parent):
                raise BridgeError("El resultado nativo no coincide con sus recibos MCP preservados")
        return result

    def _validate_preparation(self, request, result):
        action = result.get("pending_action")
        evidence, source, resume = result.get("evidence", {}), result.get("source", {}), result.get("resume", {})
        target, binding = request["target"], self.config["binding"]
        if not all(isinstance(value, dict) for value in (action, evidence, source, resume)):
            raise BridgeError("La preparación no contiene evidencia y referencia válidas.")
        if (result.get("status") != "prepared" or result.get("answer", "") or result.get("quarantined_answer", "")
                or set(action) != {"kind", "preparation_sha256"} or action.get("kind") != "commit_prepared_request"
                or not isinstance(action.get("preparation_sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", action["preparation_sha256"])
                or evidence.get("prepared") is not True or evidence.get("preparation_verified") is not True
                or evidence.get("context_match") is not True or evidence.get("verified") is not False or evidence.get("send_verified") is not False
                or type(evidence.get("fill_count")) is not int or evidence["fill_count"] != 1
                or type(evidence.get("send_count")) is not int or evidence["send_count"] != 0
                or evidence.get("request_id") != request["id"] or evidence.get("requested_mode") != request["requested_mode"]
                or evidence.get("mode_verified") is not True or evidence.get("profile_verified") is not True
                or (request["provider"] == "chatgpt" and evidence.get("account_verified") is not True)
                or source.get("advisor") != request["advisor"] or source.get("account_email") != target.get("expected_email")
                or source.get("workspace_name") != target["workspace_name"]
                or source.get("profile_name") not in (None, binding["profile_name"])
                or not self._transport_matches(source)
                or source.get("browser_family") != "chrome"
                or not source.get("tab_id") or source.get("tab_id") != resume.get("tab_id")
                or not isinstance(resume.get("thread_id"), str) or not resume["thread_id"]
                or not isinstance(resume.get("contract_hash"), str) or not re.fullmatch(r"[a-f0-9]{64}", resume["contract_hash"])
                or resume.get("prepared") is not True or resume.get("context_match") is not True or resume.get("mode_verified") is not True
                or resume.get("submission_observed") is not False or resume.get("submission_attempt_verified") is not False
                or resume.get("preparation_sha256") != action["preparation_sha256"]):
            raise BridgeError("La preparación no acredita el dossier íntegro, ausencia de envío, cuenta, modo y pestaña.")

    def _validate_pending_action(self, request, result):
        action = result.get("pending_action")
        if action is None:
            return  # Clarification without a confirmable plan stays action_required.
        evidence, source, resume = result.get("evidence", {}), result.get("source", {}), result.get("resume", {})
        binding, target = self.config["binding"], request["target"]
        if not all(isinstance(value, dict) for value in (evidence, source, resume)):
            raise BridgeError("El plan no contiene evidencia y referencia válidas.")
        if (result.get("status") != "action_required" or request["provider"] != "chatgpt"
                or request["requested_mode"] != "deep-research" or not isinstance(action, dict)
                or set(action) != {"kind", "plan_sha256", "plan_text", "control_name"}
                or action["kind"] != "confirm_research_plan"
                or not isinstance(action["plan_text"], str) or not 1 <= len(action["plan_text"]) <= 50000
                or hashlib.sha256(action["plan_text"].encode("utf-8")).hexdigest() != action["plan_sha256"]
                or not isinstance(action["control_name"], str) or not 1 <= len(action["control_name"]) <= 120
                or evidence.get("plan_observed") is not True or evidence.get("context_match") is not True
                or evidence.get("request_id") != request["id"] or evidence.get("requested_mode") != "deep-research"
                or evidence.get("mode_verified") is not True or evidence.get("account_verified") is not True
                or evidence.get("profile_verified") is not True or source.get("advisor") != request["advisor"]
                or source.get("account_email") != target.get("expected_email") or source.get("workspace_name") != target["workspace_name"]
                or source.get("profile_name") not in (None, binding["profile_name"])
                or not self._transport_matches(source)
                or source.get("browser_family") != "chrome"
                or not source.get("tab_id") or source.get("tab_id") != resume.get("tab_id")
                or resume.get("submission_observed") is not True or resume.get("context_match") is not True):
            raise BridgeError("El plan no acredita su contenido, solicitud, cuenta, modo y pestaña.")

    @staticmethod
    def _write_once(path, data):
        regular_path(path)
        try:
            with path.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            if path.read_bytes() != data:
                raise BridgeError("El archivo de evidencia ya existe con otro contenido; no se reemplazó.")

    def archive(self, identity):
        """Write the complete verified report to this project's bound root only."""
        with self.bridge.db() as db:
            row = self._row(db, identity, verify=True)
        if row["status"] != "completed":
            raise BridgeError("Sólo se archiva un informe completo y verificado.")
        request, result = json.loads(row["request"]), json.loads(row["result"])
        self._validate_result(request, result)
        binding = self._binding(request["project"])
        folder = regular_path(Path(binding["project_root"]) / ".ai-control" / "research" / identity)
        folder.mkdir(parents=True, exist_ok=True)
        regular_path(folder)
        files = {"report.md": result["answer"].encode("utf-8"),
                 "dossier.json": (json.dumps(json.loads(row["dossier"]), ensure_ascii=False, indent=2) + "\n").encode(),
                 "receipt.json": (json.dumps({k: v for k, v in result.items() if k != "answer"}, ensure_ascii=False, indent=2) + "\n").encode()}
        with self.bridge.db() as db:
            metrics = self._phase_metrics(db, identity)
        if metrics["measured_phases"]:
            files["phase_metrics.json"] = (json.dumps(metrics, ensure_ascii=False, indent=2) + "\n").encode()
        archive = {"directory": str(folder), "files": {}}
        for name, data in files.items():
            self._write_once(folder / name, data)
            archive["files"][name] = {"path": str(folder / name), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        with self.bridge.db() as db:
            db.execute("UPDATE research_jobs SET archive=? WHERE id=?", (json.dumps(archive), identity))
        return archive


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).parent / "runtime")
    parser.add_argument("--config", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    submit = sub.add_parser("submit")
    submit.add_argument("--packet", required=True, type=Path)
    for action in ("send", "get", "collect", "archive"):
        p = sub.add_parser(action)
        p.add_argument("request_id")
        if action == "get":
            p.add_argument("--include-report", action="store_true")
    plan = sub.add_parser("confirm-plan")
    plan.add_argument("request_id")
    plan.add_argument("--plan-sha256", required=True)
    for action in ('commit','recover-commit'):
        commit = sub.add_parser(action)
        commit.add_argument("request_id")
        commit.add_argument("--preparation-sha256", required=True)
        if action=='recover-commit':commit.add_argument('--blocked-receipt-sha256',required=True)
    args = parser.parse_args()
    try:
        broker = ResearchBroker(args.root, args.config)
        if args.command == "submit":
            data = regular_path(args.packet).read_bytes()
            if len(data) > MAX_PACKET_BYTES:
                raise BridgeError("Paquete JSON demasiado grande.")
            result = broker.submit(json.loads(data.decode("utf-8-sig")))
        elif args.command == "get":
            result = broker.get(args.request_id, include_report=args.include_report)
        elif args.command == "confirm-plan":
            result = broker.confirm_plan(args.request_id, args.plan_sha256)
        elif args.command == "commit":
            result = broker.commit(args.request_id, args.preparation_sha256)
        elif args.command == "recover-commit":
            result = broker.recover_commit(args.request_id,args.preparation_sha256,args.blocked_receipt_sha256)
        else:
            result = getattr(broker, args.command)(args.request_id)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
