"""Bounded, project-scoped controller cache; never accesses the memory vault."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import uuid

TTL_SECONDS = 30.0  # STATE and knowledge are returned together.
LEASE_SECONDS = 60.0
COOLDOWN_SECONDS = 30.0


def settings_hash(settings):
    fields = {"schema": 1, "enabled": settings.get("enabled") is True,
              "projects": settings.get("projects", {}),
              **{k: str(settings.get(k, "")) for k in ("python", "server", "vault")},
              "timeout_seconds": max(0.2, min(float(settings.get("timeout_seconds", 2.7)), 2.7)),
              "context_chars": max(200, min(int(settings.get("context_chars", 1400)), 6000))}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def utc_stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


class ReadCache:
    def __init__(self, root, settings, config_path=None):
        self.root, self.settings = Path(root).resolve(), settings
        self.signature = settings_hash(settings)
        self.path = self.root / "memory-bridge" / "read-cache.sqlite"
        self.config_path = Path(config_path) if config_path else self.root / "config" / "obsidian-bridge.json"

    def _allowed(self, project):
        try:
            from .project_binding import namespace_for
            return namespace_for(project, self.root, self.config_path, self.settings) == project
        except Exception:
            return False

    def _safe_path(self, path):
        cursor = self.root
        for part in path.relative_to(self.root).parts:
            cursor /= part
            if cursor.is_symlink() or getattr(cursor, "is_junction", lambda: False)():
                raise ValueError("unsafe_cache_path")
        if path.resolve().is_relative_to(Path(self.settings["vault"]).resolve()):
            raise ValueError("unsafe_cache_path")

    @contextmanager
    def db(self, write=False):
        self._safe_path(self.path)
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        uri = str(self.path) if write else self.path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=not write, timeout=0.05)) as c:
            if write:
                c.execute("CREATE TABLE IF NOT EXISTS entries (key TEXT PRIMARY KEY, project TEXT, settings_hash TEXT, query_hash TEXT, max_chars INTEGER, created REAL, payload TEXT)")
                c.execute("CREATE TABLE IF NOT EXISTS refresh (operation TEXT, project TEXT, settings_hash TEXT, token TEXT, lease_until REAL, last_attempt REAL, PRIMARY KEY(operation,project,settings_hash))")
            with c:
                yield c

    def key(self, project, query, max_chars):
        query_hash = hashlib.sha256(query.encode("utf-8")).hexdigest()
        key = hashlib.sha256(f"1\0{project}\0{self.signature}\0{query_hash}\0{max_chars}".encode()).hexdigest()
        return key, query_hash

    def get(self, project, query, max_chars, *, max_age_seconds=TTL_SECONDS):
        if not self._allowed(project):
            return None
        key, _ = self.key(project, query, max_chars)
        try:
            with self.db() as c:
                row = c.execute("SELECT created,payload FROM entries WHERE key=? AND project=? AND settings_hash=? AND max_chars=?", (key, project, self.signature, max_chars)).fetchone()
            if row:
                age = time.time() - row[0]
                # Only the explicit lifecycle continuity helper opts into dated
                # last-known-good reuse; normal factual queries retain 30s TTL.
                maximum = max(0.0, min(float(max_age_seconds), 3600.0))
                if 0 <= age <= maximum:
                    data = json.loads(row[1])
                    if data.get("available") is True and isinstance(data.get("context"), str) and len(data["context"]) <= max_chars:
                        return {**data, "cache_age_seconds": round(age, 3), "from_cache": True}
        except Exception:
            pass
        return None

    def _health_path(self, project):
        if not self._allowed(project):
            raise ValueError("invalid_project")
        path = self.root / "runtime" / "memory-read-health" / (project + ".json")
        self._safe_path(path)
        return path

    def health(self, project):
        try:
            data = json.loads(self._health_path(project).read_text(encoding="utf-8"))
            if data.get("schema") == 1 and data.get("project") == project and data.get("settings_hash") == self.signature:
                return data
        except Exception:
            pass
        return {}

    def finish(self, project, query, max_chars, data, elapsed_ms, token=None):
        if not self._allowed(project):
            return False
        now = time.time()
        key, query_hash = self.key(project, query, max_chars)
        previous = self.health(project)
        success = data.get("available") is True
        with self.db(write=True) as c:
            if token is not None and not c.execute("SELECT 1 FROM refresh WHERE operation='read' AND project=? AND settings_hash=? AND token=? AND lease_until>=?", (project, self.signature, token, now)).fetchone():
                return False
            if success:
                payload = {k: data[k] for k in ("available", "category", "context", "revisions", "retrieved_utc", "query_match", "search_matches") if k in data}
                c.execute("INSERT OR REPLACE INTO entries VALUES(?,?,?,?,?,?,?)", (key, project, self.signature, query_hash, max_chars, now, json.dumps(payload, ensure_ascii=False)))
                c.execute("DELETE FROM entries WHERE key NOT IN (SELECT key FROM entries ORDER BY created DESC LIMIT 32)")
            if token is not None:
                c.execute("UPDATE refresh SET lease_until=0 WHERE operation='read' AND project=? AND settings_hash=? AND token=?", (project, self.signature, token))
        receipt = {"schema": 1, "project": project, "settings_hash": self.signature,
                   "observed_at": utc_stamp(now), "last_success_at": utc_stamp(now) if success else previous.get("last_success_at"),
                   "cache_updated_at": utc_stamp(now) if success else previous.get("cache_updated_at"),
                   "category": "ready" if success else "memory_unavailable", "elapsed_ms": round(elapsed_ms, 1),
                   "query_hash": query_hash, "max_chars": max_chars}
        path = self._health_path(project)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            temporary.write_text(json.dumps(receipt, sort_keys=True), encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return True

    def schedule(self, project, query, max_chars, operation="read", event_id=None):
        """One bounded child per project/settings/operation; no query in argv."""
        now, token = time.time(), uuid.uuid4().hex
        try:
            if not self._allowed(project) or operation not in {"read", "delivery"}:
                return False
            if event_id is not None and (operation != "delivery" or not isinstance(event_id, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}", event_id)):
                return False
            with self.db(write=True) as c:
                c.execute("BEGIN IMMEDIATE")
                row = c.execute("SELECT lease_until,last_attempt FROM refresh WHERE operation=? AND project=? AND settings_hash=?", (operation, project, self.signature)).fetchone()
                if row and (row[0] > now or now - row[1] < (COOLDOWN_SECONDS if operation == "read" else 2.0)):
                    return False
                c.execute("INSERT OR REPLACE INTO refresh VALUES(?,?,?,?,?,?)", (operation, project, self.signature, token, now + LEASE_SECONDS, now))
            worker = Path(__file__).with_name("memory_cache_worker.py")
            python = Path(self.settings["python"])
            if not python.is_absolute() or not python.is_file() or not worker.is_file():
                raise ValueError("worker_unavailable")
            job = json.dumps({"root": str(self.root), "settings_hash": self.signature, "project": project,
                              "query": query, "max_chars": max_chars, "token": token, "operation": operation,
                              "config_path": str(self.config_path), "event_id": event_id})
            env = {k: os.environ[k] for k in ("SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP") if k in os.environ}
            env["PYTHONUTF8"] = "1"
            child = subprocess.Popen([str(python), "-B", str(worker)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                child.stdin.write(job.encode("utf-8"))
                child.stdin.close()
            except Exception:
                child.kill()
                raise
            return True
        except Exception:
            try:
                with self.db(write=True) as c:
                    c.execute("UPDATE refresh SET lease_until=0 WHERE operation=? AND project=? AND settings_hash=? AND token=?", (operation, project, self.signature, token))
            except Exception:
                pass
            return False

    def status(self, project):
        if not self._allowed(project):
            return {"category": "disabled_for_project", "entries": 0}
        receipt, result = self.health(project), {"entries": 0, "refresh_running": False}
        try:
            with self.db() as c:
                row = c.execute("SELECT count(*),max(created) FROM entries WHERE project=? AND settings_hash=?", (project, self.signature)).fetchone()
                result["entries"] = row[0]
                age = time.time() - row[1] if row[1] else None
                result["cache_age_seconds"] = round(age, 3) if age is not None and age >= 0 else None
                lease = c.execute("SELECT lease_until FROM refresh WHERE operation='read' AND project=? AND settings_hash=?", (project, self.signature)).fetchone()
                result["refresh_running"] = bool(lease and lease[0] > time.time())
        except Exception:
            pass
        return {**result, **receipt}

    def invalidate(self, project):
        if not self._allowed(project):
            return
        if not self.path.exists():
            return
        with self.db(write=True) as c:
            c.execute("DELETE FROM entries WHERE project=? AND settings_hash=?", (project, self.signature))
            # An earlier in-flight read must not repopulate data after a write.
            c.execute("UPDATE refresh SET token='',lease_until=0 WHERE operation='read' AND project=? AND settings_hash=?", (project, self.signature))

    def delivery_lease(self, project, token, release=False):
        if not self._allowed(project):
            return False
        with self.db(write=release) as c:
            if release:
                c.execute("UPDATE refresh SET lease_until=0 WHERE operation='delivery' AND project=? AND settings_hash=? AND token=?", (project, self.signature, token))
            else:
                return bool(c.execute("SELECT 1 FROM refresh WHERE operation='delivery' AND project=? AND settings_hash=? AND token=? AND lease_until>?", (project, self.signature, token, time.time())).fetchone())
