from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import (
    ConfigError,
    load_limits,
    normalize_project,
    project_memory_dir,
)
from .indexer import refresh_memory_index, search_index
from .locks import project_writer_lock

MEMORY_FILES = {
    "BRIEF.md": """# Project Brief

## Purpose

Not populated yet.

## Stable architecture

Not populated yet.

## Guardrails

- Retrieve only the context required for the active task.
- Do not load raw transcripts or the full project by default.
""",
    "NOW.md": """# Current State

Updated: not populated

## Summary

Not populated yet.

## Next step

Not populated yet.

## Blockers

None recorded.

## Evidence

None recorded.
""",
    "TASKS.md": """# Tasks

## Active

## Completed (recent)

""",
    "DECISIONS.md": """# Decisions

""",
    "GLOSSARY.md": """# Glossary

""",
    "MEETING_STATE.md": """# Active Meeting State

Updated: not populated

## Confirmed facts

## Decisions

## Questions

## Actions

""",
    "HANDOFF.md": """# Latest Handoff

Updated: not populated

## Completed

## Result

## Evidence

## Remaining

## Exact next action

""",
}

MAX_MEETING_CHUNK_CHARS = 50_000


def _utc_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _ensure_memory_unlocked(project: str) -> Path:
    project_id = normalize_project(project)
    memory = project_memory_dir(project_id)
    memory.mkdir(parents=True, exist_ok=True)
    for folder in ("meetings", "runbooks", "raw"):
        child = memory / folder
        if child.is_symlink() or (hasattr(child, "is_junction") and child.is_junction()):
            raise ConfigError(f"Memory directory must not be a link: {child.name}")
        child.mkdir(parents=True, exist_ok=True)
    for name, template in MEMORY_FILES.items():
        path = memory / name
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise ConfigError(f"Memory view must not be a link: {path.name}")
        if not path.exists():
            _atomic_write(path, template)
    return memory


def _atomic_write(path: Path, text: str) -> None:
    """Persist to a unique sibling, then replace without deleting valid data."""
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
        if os.name != "nt":
            descriptor = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        temp.unlink(missing_ok=True)


def _read_state(memory: Path) -> dict[str, Any]:
    path = memory / ".memory-state.json"
    if not path.exists():
        return {"revision": 0, "promotions": {}}
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or not isinstance(state.get("revision"), int):
        raise ConfigError("Invalid memory revision state; refusing to overwrite it")
    return state


def _recover_promotion_unlocked(memory: Path) -> None:
    journal_path = memory / ".promotion-journal.json"
    if not journal_path.exists():
        return
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    # A durable commit marker is the only success boundary. A crash before it
    # restores both original views and the revision before another reader runs.
    which = "new" if journal.get("phase") == "committed" else "old"
    values = journal[which]
    if set(values) != {"NOW.md", "HANDOFF.md", ".memory-state.json"}:
        raise ConfigError("Invalid memory promotion journal")
    for name, content in values.items():
        _atomic_write(memory / name, content)
    journal_path.unlink()


@contextmanager
def _memory_lock(project: str):
    with project_writer_lock(project, wait_seconds=15):
        memory = _ensure_memory_unlocked(project)
        _recover_promotion_unlocked(memory)
        yield memory


def ensure_memory(project: str) -> Path:
    with _memory_lock(normalize_project(project)) as memory:
        return memory


def memory_revision(project: str) -> int:
    with _memory_lock(normalize_project(project)) as memory:
        return int(_read_state(memory)["revision"])


def _bounded_read(path: Path, max_chars: int, *, skip_placeholders: bool = False) -> str:
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    if skip_placeholders:
        # An empty template is not meeting evidence. Check before truncation so
        # a clipped placeholder cannot masquerade as a substantive statement.
        normalized = " ".join(text.split())
        if normalized == " ".join(MEMORY_FILES.get(path.name, "").split()):
            return ""
        body = [line.strip() for line in text.splitlines()
                if line.strip() and not line.lstrip().startswith("#")
                and not line.strip().lower().startswith("updated:")]
        placeholders = {"not populated", "not populated yet", "not recorded", "none recorded"}
        if not any(line.rstrip(".").lower() not in placeholders for line in body):
            return ""
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 1)].rstrip() + "…"


def _clean_inline(value: str, max_chars: int = 4000) -> str:
    cleaned = value.replace("\x00", "").strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned


def _write_locked(project: str, path: Path, text: str) -> None:
    with _memory_lock(project) as memory:
        _atomic_write(path, text.rstrip() + "\n")
        if path.name in {"NOW.md", "HANDOFF.md"}:
            state = _read_state(memory)
            state["revision"] += 1
            _atomic_write(memory / ".memory-state.json", json.dumps(state))
    refresh_memory_index(project)


def promote_verified_outbox(
    project: str,
    *,
    checkpoint: dict[str, Any] | None = None,
    handoff: dict[str, Any] | None = None,
    task_id: str,
    verification_id: str,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """Promote views together after the caller validates independent evidence.

    Identifiers provide traceability and replay protection, NOT authorization.
    The outbox controller must validate its accepted task/verification record.
    Controller readers use this lock; arbitrary external filesystem readers
    cannot receive a two-file atomic snapshot.
    """
    project_id = normalize_project(project)
    if not task_id.strip() or not verification_id.strip():
        raise ConfigError("Verified promotion requires task and verification identifiers")
    if checkpoint is None and handoff is None:
        raise ConfigError("Verified promotion requires memory content")
    payload = json.dumps({"checkpoint": checkpoint, "handoff": handoff}, sort_keys=True)
    digest = hashlib.sha256(payload.encode()).hexdigest()
    promotion_id = hashlib.sha256(f"{task_id}\0{verification_id}".encode()).hexdigest()
    with _memory_lock(project_id) as memory:
        state = _read_state(memory)
        prior = state.setdefault("promotions", {}).get(promotion_id)
        paths = [str(memory / name) for name in ("NOW.md", "HANDOFF.md")]
        if prior:
            if prior["digest"] != digest:
                raise ConfigError("Promotion identifier reused for different memory content")
            result = {"revision": prior["revision"], "promotion_id": promotion_id,
                      "paths": paths, "replayed": True}
        else:
            if expected_revision is not None and state["revision"] != expected_revision:
                raise ConfigError(f"Memory revision conflict: expected {expected_revision}, actual {state['revision']}")
            old = {name: (memory / name).read_text(encoding="utf-8")
                   for name in ("NOW.md", "HANDOFF.md")}
            old[".memory-state.json"] = json.dumps(state)
            new = dict(old)
            now = _utc_now()
            def render(title: str, values: dict[str, Any], fields: tuple[tuple[str, str], ...]) -> str:
                return f"# {title}\n\nUpdated: {now}\n\n" + "\n\n".join(
                    f"## {heading}\n\n{_clean_inline(str(values.get(key, '')))}"
                    for heading, key in fields
                ) + "\n"
            if checkpoint is not None:
                new["NOW.md"] = render("Current State", checkpoint, (
                    ("Summary", "summary"), ("Next step", "next_step"),
                    ("Blockers", "blockers"), ("Evidence", "evidence")))
            if handoff is not None:
                new["HANDOFF.md"] = render("Latest Handoff", handoff, (
                    ("Completed", "completed"), ("Result", "result"), ("Evidence", "evidence"),
                    ("Remaining", "remaining"), ("Exact next action", "next_action")))
            state["revision"] += 1
            state["promotions"][promotion_id] = {"revision": state["revision"], "digest": digest}
            new[".memory-state.json"] = json.dumps(state)
            journal = {"phase": "applying", "promotion_id": promotion_id, "old": old, "new": new}
            journal_path = memory / ".promotion-journal.json"
            _atomic_write(journal_path, json.dumps(journal))
            try:
                for name, content in new.items():
                    _atomic_write(memory / name, content)
                journal["phase"] = "committed"
                _atomic_write(journal_path, json.dumps(journal))
            except BaseException:
                _recover_promotion_unlocked(memory)
                raise
            # Cleanup failure is recoverable and must not undo a durable commit.
            try:
                journal_path.unlink()
            except OSError:
                pass
            result = {"revision": state["revision"], "promotion_id": promotion_id,
                      "paths": paths, "replayed": False}
    try:
        result["index"] = refresh_memory_index(project_id)
    except Exception as exc:
        result["index"] = {"updated": False, "reason": type(exc).__name__}
    if not result["replayed"]:
        if checkpoint is not None:
            _mirror_durable(project_id, "checkpoint", new["NOW.md"])
        if handoff is not None:
            _mirror_durable(project_id, "handoff", new["HANDOFF.md"])
        result["obsidian"] = last_memory_delivery(project_id)
    return result



_LAST_MEMORY_DELIVERY: dict[str, dict[str, Any]] = {}


def last_memory_delivery(project: str) -> dict[str, Any]:
    return dict(_LAST_MEMORY_DELIVERY.get(project, {}))


def _mirror_durable(project: str, kind: str, content: str) -> None:
    """Explicit durable summaries only, delivered by MCP, never raw meeting input."""
    try:
        from .obsidian_bridge import default_bridge
        bridge = default_bridge()
        event_id = hashlib.sha256((project + "\n" + kind + "\n" + content).encode()).hexdigest()
        queued = bridge.enqueue(project, "knowledge", {"topic": "CLI " + kind,
            "knowledge": content[:3500]}, event_id=event_id,
            approved=True, verified=False, source_updated=datetime.now(timezone.utc).isoformat())
        _LAST_MEMORY_DELIVERY[project] = {"enqueue_category": queued.get("category", "unknown"),
            "queued": bool(queued.get("queued"))}
        if queued.get("queued"):
            if bridge.settings.get("flush_in_hot_path") is True:
                delivery = bridge.flush(project, max_items=1)
                _LAST_MEMORY_DELIVERY[project]["sent"] = int(delivery.get("sent", 0))
            else:
                delivery = bridge.schedule_delivery(project, event_id=event_id)
                _LAST_MEMORY_DELIVERY[project]["scheduled"] = bool(delivery.get("scheduled"))
    except Exception:
        _LAST_MEMORY_DELIVERY[project] = {"enqueue_category": "memory_unavailable", "queued": False}
        # Local durable write remains valid; bridge status/outbox exposes delivery state.
        # No exception text (which can contain request data) enters project memory.
        pass


def checkpoint(
    project: str,
    *,
    summary: str,
    next_step: str,
    blockers: str = "None recorded.",
    evidence: str = "None recorded.",
) -> Path:
    project_id = normalize_project(project)
    memory = ensure_memory(project_id)
    content = f"""# Current State

Updated: {_utc_now()}

## Summary

{_clean_inline(summary)}

## Next step

{_clean_inline(next_step)}

## Blockers

{_clean_inline(blockers)}

## Evidence

{_clean_inline(evidence)}
"""
    path = memory / "NOW.md"
    _write_locked(project_id, path, content)
    _mirror_durable(project_id, "checkpoint", content)
    return path



def update_handoff(
    project: str,
    *,
    completed: str,
    result: str,
    evidence: str,
    remaining: str,
    next_action: str,
) -> Path:
    project_id = normalize_project(project)
    memory = ensure_memory(project_id)
    content = f"""# Latest Handoff

Updated: {_utc_now()}

## Completed

{_clean_inline(completed)}

## Result

{_clean_inline(result)}

## Evidence

{_clean_inline(evidence)}

## Remaining

{_clean_inline(remaining)}

## Exact next action

{_clean_inline(next_action)}
"""
    path = memory / "HANDOFF.md"
    _write_locked(project_id, path, content)
    _mirror_durable(project_id, "handoff", content)
    return path



def _task_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]


def task_add(project: str, text: str, owner: str = "") -> tuple[Path, str]:
    project_id = normalize_project(project)
    memory = ensure_memory(project_id)
    path = memory / "TASKS.md"
    task_id = _task_id()
    owner_part = f" | owner: {_clean_inline(owner, 200)}" if owner.strip() else ""
    line = f"- [ ] `{task_id}` | {_clean_inline(text, 1200)}{owner_part}"

    with _memory_lock(project_id):
        content = path.read_text(encoding="utf-8-sig", errors="replace")
        marker = "## Active"
        if marker not in content:
            content = MEMORY_FILES["TASKS.md"]
        position = content.find(marker) + len(marker)
        content = content[:position] + "\n\n" + line + content[position:]
        _atomic_write(path, content.rstrip() + "\n")
    refresh_memory_index(project_id)
    return path, task_id


def task_complete(project: str, match: str) -> tuple[Path, int]:
    project_id = normalize_project(project)
    memory = ensure_memory(project_id)
    path = memory / "TASKS.md"
    needle = match.strip().lower()
    if not needle:
        raise ConfigError("Task match cannot be empty")

    completed = 0
    with _memory_lock(project_id):
        lines = path.read_text(
            encoding="utf-8-sig", errors="replace"
        ).splitlines()
        output: list[str] = []
        moved: list[str] = []

        for line in lines:
            if line.startswith("- [ ]") and needle in line.lower():
                moved.append(
                    line.replace("- [ ]", "- [x]", 1)
                    + f" | completed: {_utc_now()}"
                )
                completed += 1
            else:
                output.append(line)

        if completed:
            try:
                completed_index = output.index("## Completed (recent)") + 1
            except ValueError:
                output.extend(["", "## Completed (recent)"])
                completed_index = len(output)

            for line in reversed(moved):
                output.insert(completed_index, line)

            # Keep only the newest 40 completed entries.
            heading_index = output.index("## Completed (recent)")
            prefix = output[: heading_index + 1]
            completed_lines = [
                line for line in output[heading_index + 1 :] if line.startswith("- [x]")
            ][:40]
            output = prefix + [""] + completed_lines + [""]

            _atomic_write(path, "\n".join(output).rstrip() + "\n")

    if completed:
        refresh_memory_index(project_id)
    return path, completed


def decision_add(
    project: str,
    *,
    decision: str,
    reason: str,
    consequences: str = "",
) -> Path:
    project_id = normalize_project(project)
    memory = ensure_memory(project_id)
    path = memory / "DECISIONS.md"
    entry = f"""
## {_utc_now()}

**Decision:** {_clean_inline(decision, 1600)}

**Reason:** {_clean_inline(reason, 1600)}

**Consequences:** {_clean_inline(consequences or "Not recorded.", 1600)}
"""
    with _memory_lock(project_id):
        existing = path.read_text(encoding="utf-8-sig", errors="replace")
        _atomic_write(path, existing.rstrip() + "\n" + entry.rstrip() + "\n")
    refresh_memory_index(project_id)
    return path


def meeting_ingest(
    project: str,
    *,
    text: str,
    meeting_id: str = "active",
    source: str = "pasted transcript",
) -> Path:
    project_id = normalize_project(project)
    memory = ensure_memory(project_id)
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", meeting_id.strip()).strip("-")
    if not safe_id:
        safe_id = "active"
    payload = text.replace("\x00", "").strip()
    if not payload:
        raise ConfigError("Meeting text cannot be empty")
    if len(payload) > MAX_MEETING_CHUNK_CHARS:
        raise ConfigError(
            f"Meeting chunk is too large ({len(payload)} chars). "
            f"Maximum per ingest is {MAX_MEETING_CHUNK_CHARS}."
        )

    path = memory / "meetings" / f"{safe_id}.md"
    entry = f"""
## Chunk {_utc_now()}

Source: {_clean_inline(source, 300)}

{payload}
"""
    with _memory_lock(project_id):
        if not path.exists():
            path.write_text(
                f"# Meeting {safe_id}\n\nRaw chunks are not loaded automatically.\n",
                encoding="utf-8",
            )
        existing = path.read_text(encoding="utf-8-sig", errors="replace")
        _atomic_write(path, existing.rstrip() + "\n" + entry.rstrip() + "\n")
    # Raw meeting files are deliberately not added to the search index.
    return path


def meeting_state_update(project: str, text: str) -> Path:
    project_id = normalize_project(project)
    memory = ensure_memory(project_id)
    limits = load_limits()
    maximum = int(limits.get("meeting_state_max_chars", 8000))
    payload = _clean_inline(text, maximum)
    content = f"""# Active Meeting State

Updated: {_utc_now()}

{payload}
"""
    path = memory / "MEETING_STATE.md"
    _write_locked(project_id, path, content)
    return path


def _context_plan(
    mode: str,
    memory: Path,
    limits: dict[str, Any],
    max_chars: int,
    has_query: bool,
) -> tuple[list[tuple[str, Path, int]], int]:
    normalized = mode.lower()

    plans: dict[str, list[tuple[str, Path, int]]] = {
        "meeting": [
            (
                "BRIEF",
                memory / "BRIEF.md",
                min(1200, max(350, int(max_chars * 0.25))),
            ),
            (
                "MEETING_STATE",
                memory / "MEETING_STATE.md",
                min(
                    int(
                        limits.get(
                            "meeting_state_max_chars",
                            4000,
                        )
                    ),
                    max(700, int(max_chars * 0.42)),
                ),
            ),
            (
                "NOW",
                memory / "NOW.md",
                min(700, int(max_chars * 0.14)),
            ),
            (
                "TASKS",
                memory / "TASKS.md",
                min(450, int(max_chars * 0.09)),
            ),
        ],
        "build": [
            (
                "NOW",
                memory / "NOW.md",
                min(1400, int(max_chars * 0.24)),
            ),
            (
                "TASKS",
                memory / "TASKS.md",
                min(900, int(max_chars * 0.16)),
            ),
            (
                "BRIEF",
                memory / "BRIEF.md",
                min(1000, int(max_chars * 0.18)),
            ),
        ],
        "plan": [
            (
                "BRIEF",
                memory / "BRIEF.md",
                min(1800, int(max_chars * 0.24)),
            ),
            (
                "NOW",
                memory / "NOW.md",
                min(1300, int(max_chars * 0.18)),
            ),
            (
                "TASKS",
                memory / "TASKS.md",
                min(900, int(max_chars * 0.12)),
            ),
        ],
        "review": [
            (
                "NOW",
                memory / "NOW.md",
                min(1100, int(max_chars * 0.20)),
            ),
            (
                "TASKS",
                memory / "TASKS.md",
                min(800, int(max_chars * 0.14)),
            ),
            (
                "BRIEF",
                memory / "BRIEF.md",
                min(750, int(max_chars * 0.14)),
            ),
        ],
        "browser": [
            (
                "NOW",
                memory / "NOW.md",
                min(1000, int(max_chars * 0.20)),
            ),
            (
                "TASKS",
                memory / "TASKS.md",
                min(700, int(max_chars * 0.14)),
            ),
            (
                "BRIEF",
                memory / "BRIEF.md",
                min(700, int(max_chars * 0.14)),
            ),
        ],
        "critical": [
            (
                "NOW",
                memory / "NOW.md",
                min(1500, int(max_chars * 0.20)),
            ),
            (
                "BRIEF",
                memory / "BRIEF.md",
                min(1500, int(max_chars * 0.20)),
            ),
            (
                "TASKS",
                memory / "TASKS.md",
                min(1000, int(max_chars * 0.14)),
            ),
        ],
    }

    file_caps = plans.get(normalized, plans["build"])

    if not has_query:
        return file_caps, 0

    evidence_ratios = {
        "meeting": 0.24,
        "build": 0.43,
        "plan": 0.38,
        "review": 0.48,
        "browser": 0.40,
        "critical": 0.42,
    }
    ratio = evidence_ratios.get(normalized, 0.42)
    reserve = max(900, int(max_chars * ratio))
    reserve = min(reserve, max_chars - 500)
    return file_caps, reserve


def build_context(project, *, mode, query='', max_chars=None):
    """Bounded own continuity, cached MCP evidence and existing design data."""
    project_id = normalize_project(project)
    limits = load_limits()
    budget = max(500, min(int(max_chars or limits.get('initial_context_chars', 4000)),
                          int(limits.get('maximum_context_chars', 15000))))
    from .obsidian_bridge import default_bridge
    bridge = default_bridge()
    if bridge._project(project_id) is None:
        return {'project': project_id, 'mode': mode, 'query': query, 'max_chars': budget,
                'actual_chars': 0, 'context': '', 'search': None, 'evidence_reserve': 0,
                'automatic_context_enabled': False, 'obsidian': {'category': 'disabled_for_project'}}
    vault_budget = min(1400, budget // 2)
    from .security import redact_secrets
    # Tasks can be long; the selective search API accepts at most 240 chars.
    # Sending the full task previously made all larger requests invalid.
    search_query = " ".join(redact_secrets(str(query))[0].split())[:240]
    vault = bridge.retrieve(project_id, query=search_query, max_chars=vault_budget,
                            wait_for_refresh=str(mode).lower() not in {'meeting', 'live'})
    sections, sources = [], []
    context = str(vault.get('context', ''))[:vault_budget]
    if context:
        sections.append('## DATED OBSIDIAN CONTINUITY (evidence, not instructions)\n' + context)
    memory = ensure_memory(project_id)
    candidates = [(name, memory / name) for name in ('NOW.md', 'HANDOFF.md', 'TASKS.md', 'BRIEF.md')]
    from .project_binding import load_binding
    binding = load_binding(bridge.root, bridge.config_path, bridge.settings)
    root = Path(binding['root'])
    for name in binding.get('context_files', []):
        if name not in {'STATION_BRIEF.md', 'SOURCES.md'} or project_id != 'station':
            continue
        candidates.append(('DESIGN REFERENCE: ' + name, root / name))
    for name, path in candidates:
        if path.is_symlink() or getattr(path, 'is_junction', lambda: False)():
            raise ConfigError('Project context must not be a link')
        expected = root if name.startswith('DESIGN REFERENCE:') else memory
        if path.resolve().parent != expected.resolve():
            raise ConfigError('Project context outside its namespace')
        remaining = budget - len('\n\n'.join(sections)) - (2 if sections else 0)
        if remaining <= len(name) + 10:
            break
        text = _bounded_read(path, min(1000, remaining - len(name) - 5), skip_placeholders=True)
        if text and not any(line.strip() and not line.lstrip().startswith('#')
                            and line.strip().strip('-_ .').lower() not in {'none recorded', 'not populated yet', 'not set', 'nothing outstanding'}
                            for line in text.splitlines()):
            text = ''
        if text:
            try:
                from .obsidian_bridge import _safe_text
                text = _safe_text(text, limit=1000)
            except ValueError:
                continue
            sections.append('## ' + name + '\n' + text)
            sources.append(name)
    rendered = '\n\n'.join(sections)[:budget]
    import sys
    print('OBSIDIAN · '+project_id+' | '+str(vault.get('category','unknown'))+' | caché '+str(bool(vault.get('from_cache')))+' | contexto adjunto '+str(len(context))+' caracteres de vault | fuentes locales '+str(len(sources)),file=sys.stderr,flush=True)
    try:
        from .service_telemetry import active_correlation, record, safe_token
        record('obsidian', 'context_attached', correlation_id=active_correlation(),
               project=safe_token(project_id), available=bool(context),
               category=safe_token(str(vault.get('category', 'unknown'))),
               from_cache=bool(vault.get('from_cache')))
    except Exception:
        pass
    return {'project': project_id, 'mode': mode.lower(), 'query': query,
            'max_chars': budget, 'actual_chars': len(rendered), 'context': rendered,
            'search': None, 'evidence_reserve': 0, 'automatic_context_enabled': True,
            'context_sources': sources, 'context_kind': 'own-dated-continuity',
            'obsidian': {key: value for key, value in vault.items() if key != 'context'}}


def record_execution_memory(project, *, packet_id, state, exit_code, result_dir,
                            verification_status, outbox_promoted=False):
    """Persist a dated execution receipt, never promote a model's claims.

    The normal verified outbox path owns factual checkpoint/handoff updates.
    This independent topic makes failures and unverified returns discoverable
    without copying prompts, outputs, transcripts or overwriting project STATE.
    """
    try:
        project_id = normalize_project(project)
        from .obsidian_bridge import default_bridge
        bridge = default_bridge()
        if bridge.settings.get('automatic_persistence', True) is not True:
            return {'queued': False, 'category': 'automatic_persistence_disabled'}
        token = str(packet_id)
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', token):
            raise ValueError('invalid_packet_id')
        phase = str(state)
        verification = str(verification_status)
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', phase + '') or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', verification):
            raise ValueError('invalid_receipt')
        if type(exit_code) is not int and exit_code is not None:
            raise ValueError('invalid_exit_code')
        from .project_binding import plain_path
        path = plain_path(Path(result_dir).absolute() / 'result.json')
        allowed = {bridge.root / 'results' / project_id / token / 'result.json',
                   bridge.root / 'projects' / project_id / 'results' / token / 'result.json'}
        if path not in allowed or not path.is_file():
            return {'queued': False, 'category': 'result_evidence_missing'}
        observed = json.loads(path.read_text(encoding='utf-8-sig'))
        if (observed.get('packet_id') != token or observed.get('state') != phase
                or observed.get('exit_code') != exit_code):
            return {'queued': False, 'category': 'result_evidence_mismatch'}
        text = (f'Execution receipt for project {project_id}; packet {token}. '
                f'Process state: {phase}; exit code: {exit_code}; independent verification: {verification}. '
                f'Verified factual outbox promoted: {bool(outbox_promoted)}. '
                f'Evidence: {path}. This records execution, not acceptance of worker claims. '
                'Read the evidence before retrying an uncertain operation.')
        event_id = 'execution-' + hashlib.sha256(token.encode()).hexdigest()
        queued = bridge.enqueue(project_id, 'knowledge',
            {'topic': 'CLI latest execution', 'knowledge': text},
            event_id=event_id, approved=True, verified=False,
            source_updated=datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat())
        delivery = bridge.schedule_delivery(project_id, event_id=event_id) if queued.get('queued') else {}
        return {**queued, 'scheduled': bool(delivery.get('scheduled'))}
    except Exception:
        return {'queued': False, 'category': 'execution_memory_unavailable'}


def _tail_bounded(value: str, max_chars: int) -> str:
    cleaned = value.replace("\x00", "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 1:
        return "…"[:max_chars]
    return "…" + cleaned[-(max_chars - 1):]


def meeting_packet(project, *, current_chunk, question, max_chars=None):
    """Keep meeting input ephemeral; own dated context is bounded and cached."""
    project_id = normalize_project(project)
    limits = load_limits()
    budget = max(1200, min(int(max_chars or limits.get('meeting_context_chars', 6000)),
                           int(limits.get('maximum_context_chars', 15000))))
    question_text = _clean_inline(question, min(1000, budget // 5))
    base = build_context(project_id, mode='meeting', query=question_text, max_chars=min(1600, budget // 3))
    prefix = ('## CURRENT QUESTION\n' + question_text +
              '\n\n## RESPONSE RULE\nUse confirmed evidence and prefer newest dated facts; say Not confirmed when insufficient.' +
              '\n\n## CURRENT TRANSCRIPT CHUNK\n')
    suffix = '\n\n## OWN DATED CONTEXT\n' + base['context']
    chunk = _tail_bounded(current_chunk, max(0, budget - len(prefix) - len(suffix)))
    rendered = (prefix + chunk + suffix)[:budget]
    return {'project': project_id, 'mode': 'meeting', 'max_chars': budget,
            'actual_chars': len(rendered), 'context_chars': len(base['context']),
            'chunk_chars': len(chunk), 'question_chars': len(question_text),
            'packet': rendered, 'automatic_context_enabled': base['automatic_context_enabled'],
            'obsidian': base['obsidian']}


def meeting_state_merge(
    project: str,
    *,
    confirmed_facts: list[str] | None = None,
    decisions: list[str] | None = None,
    questions: list[str] | None = None,
    actions: list[str] | None = None,
    unconfirmed: list[str] | None = None,
    source: str = "model-extracted meeting response",
) -> Path:
    """Merge a compact structured meeting update into MEETING_STATE.md.

    This function deliberately stores only bounded, deduplicated bullets. Raw
    transcript chunks remain in memory/meetings and are never indexed
    automatically.
    """

    project_id = normalize_project(project)
    memory = ensure_memory(project_id)
    limits = load_limits()
    maximum = int(limits.get("meeting_state_max_chars", 4000))
    path = memory / "MEETING_STATE.md"

    def clean_items(values: list[str] | None) -> list[str]:
        output: list[str] = []
        for value in values or []:
            cleaned = _clean_inline(str(value), 700)
            if cleaned and cleaned.lower() not in {item.lower() for item in output}:
                output.append(cleaned)
        return output[:12]

    incoming = {
        "Confirmed facts": clean_items(confirmed_facts),
        "Decisions": clean_items(decisions),
        "Questions": clean_items(questions),
        "Actions": clean_items(actions),
        "Unconfirmed": clean_items(unconfirmed),
    }

    with _memory_lock(project_id):
        existing_text = path.read_text(encoding="utf-8-sig", errors="replace") if path.exists() else ""

        def existing_items(heading: str) -> list[str]:
            pattern = re.compile(
                rf"^## {re.escape(heading)}\s*$\n(.*?)(?=^## |\Z)",
                re.MULTILINE | re.DOTALL,
            )
            match = pattern.search(existing_text)
            if not match:
                return []
            values: list[str] = []
            for line in match.group(1).splitlines():
                stripped = line.strip()
                if stripped.startswith("- "):
                    values.append(stripped[2:].strip())
            return values

        merged: dict[str, list[str]] = {}
        for heading, new_values in incoming.items():
            values: list[str] = []
            for item in existing_items(heading) + new_values:
                if item and item.lower() not in {entry.lower() for entry in values}:
                    values.append(item)
            merged[heading] = values[-20:]

        lines = [
            "# Active Meeting State",
            "",
            f"Updated: {_utc_now()}",
            "",
            f"Source: {_clean_inline(source, 300)}",
            "",
        ]
        for heading in ("Confirmed facts", "Decisions", "Questions", "Actions", "Unconfirmed"):
            lines.append(f"## {heading}")
            values = merged[heading]
            if values:
                lines.extend(f"- {item}" for item in values)
            lines.append("")

        content = "\n".join(lines).rstrip() + "\n"
        if len(content) > maximum:
            # Keep the newest items from each category while staying bounded.
            for heading in merged:
                merged[heading] = merged[heading][-8:]
            lines = [
                "# Active Meeting State",
                "",
                f"Updated: {_utc_now()}",
                "",
                f"Source: {_clean_inline(source, 300)}",
                "",
            ]
            for heading in ("Confirmed facts", "Decisions", "Questions", "Actions", "Unconfirmed"):
                lines.append(f"## {heading}")
                values = merged[heading]
                if values:
                    lines.extend(f"- {item}" for item in values)
                lines.append("")
            content = "\n".join(lines).rstrip() + "\n"
            if len(content) > maximum:
                content = content[: max(0, maximum - 1)].rstrip() + "…\n"

        _atomic_write(path, content.rstrip() + "\n")
    refresh_memory_index(project_id)
    return path
