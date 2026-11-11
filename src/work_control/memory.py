from __future__ import annotations

import re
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


def ensure_memory(project: str) -> Path:
    project_id = normalize_project(project)
    memory = project_memory_dir(project_id)
    memory.mkdir(parents=True, exist_ok=True)
    for folder in ("meetings", "runbooks", "raw"):
        (memory / folder).mkdir(parents=True, exist_ok=True)
    for name, template in MEMORY_FILES.items():
        path = memory / name
        if not path.exists():
            path.write_text(template, encoding="utf-8")
    return memory


def _bounded_read(path: Path, max_chars: int) -> str:
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 1)].rstrip() + "…"


def _clean_inline(value: str, max_chars: int = 4000) -> str:
    cleaned = value.replace("\x00", "").strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned


def _write_locked(project: str, path: Path, text: str) -> None:
    with project_writer_lock(project):
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(text.rstrip() + "\n", encoding="utf-8")
        temp.replace(path)
    refresh_memory_index(project)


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
    return path


def _task_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def task_add(project: str, text: str, owner: str = "") -> tuple[Path, str]:
    project_id = normalize_project(project)
    memory = ensure_memory(project_id)
    path = memory / "TASKS.md"
    task_id = _task_id()
    owner_part = f" | owner: {_clean_inline(owner, 200)}" if owner.strip() else ""
    line = f"- [ ] `{task_id}` | {_clean_inline(text, 1200)}{owner_part}"

    with project_writer_lock(project_id):
        content = path.read_text(encoding="utf-8-sig", errors="replace")
        marker = "## Active"
        if marker not in content:
            content = MEMORY_FILES["TASKS.md"]
        position = content.find(marker) + len(marker)
        content = content[:position] + "\n\n" + line + content[position:]
        temp = path.with_suffix(".md.tmp")
        temp.write_text(content.rstrip() + "\n", encoding="utf-8")
        temp.replace(path)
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
    with project_writer_lock(project_id):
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

            temp = path.with_suffix(".md.tmp")
            temp.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")
            temp.replace(path)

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
    with project_writer_lock(project_id):
        existing = path.read_text(encoding="utf-8-sig", errors="replace")
        temp = path.with_suffix(".md.tmp")
        temp.write_text(existing.rstrip() + "\n" + entry.rstrip() + "\n", encoding="utf-8")
        temp.replace(path)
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
    with project_writer_lock(project_id):
        if not path.exists():
            path.write_text(
                f"# Meeting {safe_id}\n\nRaw chunks are not loaded automatically.\n",
                encoding="utf-8",
            )
        existing = path.read_text(encoding="utf-8-sig", errors="replace")
        temp = path.with_suffix(".md.tmp")
        temp.write_text(existing.rstrip() + "\n" + entry.rstrip() + "\n", encoding="utf-8")
        temp.replace(path)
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
                "BRIEF",
                memory / "BRIEF.md",
                min(550, int(max_chars * 0.11)),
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


def build_context(
    project: str,
    *,
    mode: str,
    query: str = "",
    max_chars: int | None = None,
) -> dict[str, Any]:
    project_id = normalize_project(project)
    memory = ensure_memory(project_id)
    limits = load_limits()

    maximum = int(
        limits.get("maximum_context_chars", 15000)
    )
    if max_chars is None:
        max_chars = int(
            limits.get("initial_context_chars", 6000)
        )
    max_chars = max(500, min(int(max_chars), maximum))

    has_query = bool(query.strip())
    file_caps, evidence_reserve = _context_plan(
        mode,
        memory,
        limits,
        max_chars,
        has_query,
    )
    file_budget = max_chars - evidence_reserve

    sections: list[tuple[str, str]] = []
    used = 0
    for title, path, cap in file_caps:
        remaining = file_budget - used
        if remaining <= 100:
            break
        text = _bounded_read(
            path,
            min(cap, remaining),
        )
        if text:
            rendered = f"## {title}\n{text}"
            if len(rendered) > remaining:
                rendered = (
                    rendered[
                        : max(0, remaining - 1)
                    ].rstrip()
                    + "…"
                )
            sections.append((title, rendered))
            used += len(rendered) + 2

    search_payload: dict[str, Any] | None = None
    if has_query and used < max_chars - 300:
        search_budget = max_chars - used
        search_payload = search_index(
            project_id,
            query,
            top=int(
                limits.get("maximum_results", 3)
            ),
            max_chars=search_budget,
        )
        rendered_results = []
        for result in search_payload["results"]:
            freshness = (
                result.get("freshness_date")
                or "undated"
            )
            rendered_results.append(
                f"### {result['path']}:"
                f"{result['start_line']}-"
                f"{result['end_line']} "
                f"[{result['source_type']} | "
                f"evidence date: {freshness}]\n"
                f"{result['snippet']}"
            )

        if rendered_results:
            evidence_rule = (
                "For current-state questions, prefer explicit "
                "NOW/HANDOFF/DECISIONS and newer dated "
                "evidence. If sources conflict or "
                "verification is missing, state: "
                "Not confirmed."
            )
            rendered = (
                "## EVIDENCE RULE\n"
                + evidence_rule
                + "\n\n## RETRIEVED EVIDENCE\n"
                + "\n\n".join(rendered_results)
            )
            remaining = max_chars - used
            if len(rendered) > remaining:
                rendered = (
                    rendered[
                        : max(0, remaining - 1)
                    ].rstrip()
                    + "…"
                )
            sections.append(
                ("RETRIEVED EVIDENCE", rendered)
            )
            used += len(rendered) + 2

    context = "\n\n".join(
        section for _, section in sections
    )
    if len(context) > max_chars:
        context = (
            context[: max_chars - 1].rstrip() + "…"
        )

    return {
        "project": project_id,
        "mode": mode.lower(),
        "query": query,
        "max_chars": max_chars,
        "actual_chars": len(context),
        "context": context,
        "search": search_payload,
        "evidence_reserve": evidence_reserve,
    }


def _tail_bounded(value: str, max_chars: int) -> str:
    cleaned = value.replace("\x00", "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 1:
        return "…"[:max_chars]
    return "…" + cleaned[-(max_chars - 1):]


def meeting_packet(
    project: str,
    *,
    current_chunk: str,
    question: str,
    max_chars: int | None = None,
) -> dict[str, Any]:
    limits = load_limits()
    maximum = int(
        limits.get("maximum_context_chars", 15000)
    )
    if max_chars is None:
        max_chars = int(
            limits.get("meeting_context_chars", 6000)
        )
    max_chars = max(
        1200,
        min(int(max_chars), maximum),
    )

    question_text = _clean_inline(
        question,
        min(1000, max_chars // 5),
    )
    response_rule = (
        "Answer in no more than four lines. "
        "Use only confirmed evidence. "
        "For current-state claims, prefer the newest "
        "dated source. If evidence is insufficient or "
        "conflicting, say: Not confirmed."
    )

    fixed = (
        "## QUESTION\n"
        + question_text
        + "\n\n## RESPONSE RULE\n"
        + response_rule
        + "\n\n## CURRENT TRANSCRIPT CHUNK\n"
        + "\n\n## CONTEXT\n"
    )

    target_chunk_budget = max(
        700,
        int(max_chars * 0.38),
    )
    base_budget = max(
        500,
        max_chars
        - len(fixed)
        - target_chunk_budget,
    )

    base = build_context(
        project,
        mode="meeting",
        query=question,
        max_chars=base_budget,
    )

    available_chunk = max(
        200,
        max_chars
        - len(fixed)
        - len(base["context"]),
    )
    chunk = _tail_bounded(
        current_chunk,
        available_chunk,
    )

    packet = (
        "## QUESTION\n"
        + question_text
        + "\n\n## RESPONSE RULE\n"
        + response_rule
        + "\n\n## CURRENT TRANSCRIPT CHUNK\n"
        + chunk
        + "\n\n## CONTEXT\n"
        + base["context"]
    )

    if len(packet) > max_chars:
        overflow = len(packet) - max_chars
        context = base["context"]
        context = context[
            : max(
                0,
                len(context) - overflow - 1,
            )
        ].rstrip()
        if context:
            context += "…"
        packet = (
            "## QUESTION\n"
            + question_text
            + "\n\n## RESPONSE RULE\n"
            + response_rule
            + "\n\n## CURRENT TRANSCRIPT CHUNK\n"
            + chunk
            + "\n\n## CONTEXT\n"
            + context
        )

    return {
        "project": normalize_project(project),
        "mode": "meeting",
        "max_chars": max_chars,
        "actual_chars": len(packet),
        "context_chars": len(base["context"]),
        "chunk_chars": len(chunk),
        "question_chars": len(question_text),
        "packet": packet,
    }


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

    _write_locked(project_id, path, content)
    return path
