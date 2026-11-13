"""Resolve short follow-ups from the current conversation before paid routing.

This is reference resolution, not permission inference. It never reads other
projects, executes a task, silently truncates a transcript, or retries a job.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata


def _plain(text: str) -> str:
    value = unicodedata.normalize("NFKD", text.casefold())
    return " ".join("".join(c for c in value if not unicodedata.combining(c)).split()).strip(" .!?¡¿")


_FOLLOWUPS = {"hazlo", "dale", "adelante", "procede", "continua", "continuar",
              "continue", "go ahead", "do it", "ok adelante", "ok hazlo"}
_CHOICE = re.compile(r"^(?:(?:la|el|opcion|option|la opcion|el numero)\s+)([a-z]|\d{1,2})$")
_OPTION_LINE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:(?:opci[oó]n|option)\s+)?"
    r"([A-Za-z]|\d{1,2})\s*(?:[).:\-]|\*\*)\s*(?:\*\*)?\s*(.*)$", re.I)


def requires_resolution(task: str) -> bool:
    value = _plain(task) if isinstance(task, str) else ""
    return value in _FOLLOWUPS or _CHOICE.fullmatch(value) is not None


def _content(row: dict) -> str:
    value = row.get("content", row.get("text", ""))
    return value if isinstance(value, str) else ""


def _options(text: str) -> tuple[str, dict[str, str]]:
    preamble, blocks, current = [], {}, None
    for line in text.splitlines():
        match = _OPTION_LINE.match(line)
        if match:
            label = match.group(1).casefold()
            if label in blocks:
                return "", {}  # Multiple competing lists are ambiguous.
            current = label
            blocks[current] = [match.group(2)]
        elif current:
            blocks[current].append(line)
        else:
            preamble.append(line)
    return "\n".join(preamble).strip(), {key: "\n".join(lines).strip() for key, lines in blocks.items()}


def resolve_followup(task: str, history: list[dict], *, project: str | None = None,
                     conversation_id: str | None = None) -> dict:
    """Return an explicit task or a focused clarification without dispatch.

    ``history`` must be the caller's current conversation, oldest first. Rows
    use role/content (or role/text); optional project/conversation_id guards
    reject cross-conversation evidence. Sources are hashed, never mutated.
    Call before adding the new user message to history.
    """
    if not isinstance(task, str) or not isinstance(history, list):
        raise ValueError("invalid conversation intent input")
    result = {"original_task": task, "resolved_task": task, "status": "unchanged",
              "sources": [], "question": None, "authorization_expanded": False}
    if not requires_resolution(task):
        return result

    def clarify(question: str) -> dict:
        return {**result, "resolved_task": None, "status": "needs_clarification", "question": question}

    rows = []
    for index, row in enumerate(history[-40:]):
        if not isinstance(row, dict):
            continue
        if (project is not None and row.get("project") not in (None, project)
                or conversation_id is not None and row.get("conversation_id") not in (None, conversation_id)):
            continue
        if row.get("role") not in {"user", "assistant"}:
            continue
        content = _content(row)
        if content.strip():
            rows.append((len(history) - len(history[-40:]) + index, row, content))
    # Some frontends have already appended the current message. Do not use it
    # as its own objective or confuse it with the prior user's request.
    if rows and rows[-1][1].get("role") == "user" and rows[-1][2] == task:
        rows.pop()
    if not rows or rows[-1][1].get("role") != "assistant":
        return clarify("¿A qué propuesta o tarea de esta conversación te refieres?")
    assistant_index, assistant, proposal = rows[-1]
    if len(proposal) > 24000:
        return clarify("La propuesta anterior es demasiado extensa para resolverla sin recortarla. ¿Qué opción o tarea eliges?")
    objective_row = next((row for row in reversed(rows[:-1])
                          if row[1].get("role") == "user" and not requires_resolution(row[2])), None)
    objective = objective_row[2] if objective_row else ""
    if len(objective) > 12000:
        return clarify("¿Qué objetivo de la solicitud anterior quieres continuar? Conservaré el texto completo en el historial.")
    intro, choices = _options(proposal)
    match = _CHOICE.fullmatch(_plain(task))
    if match:
        choice = match.group(1)
        if choice not in choices or not choices[choice]:
            return clarify(f"No encuentro una opción {choice.upper()} inequívoca en la última respuesta. ¿Cuál eliges?")
        selected = f"Opción {choice.upper()} seleccionada:\n{choices[choice]}"
    else:
        alternatives = (any(label.isalpha() for label in choices)
                        or re.search(r"\b(opciones|alternativas|options|alternatives|elige|choose)\b", _plain(intro)))
        if len(choices) > 1 and alternatives:
            return clarify("La última respuesta presenta varias opciones. ¿Cuál quieres que continúe?")
        selected = proposal
        intro = ""
    parts = ["CONTINUACIÓN RESUELTA DE LA MISMA CONVERSACIÓN", f"Mensaje original del usuario: {task}"]
    if objective:
        parts.append("Objetivo previo del usuario:\n" + objective)
    if intro:
        parts.append("Contexto de la propuesta:\n" + intro)
    parts.append(selected)
    parts.append("Conserva las restricciones vigentes y revisa el estado actual antes de continuar. "
                 "Esta resolución de referencia no autoriza nuevas operaciones fuera del encargo ni repetir "
                 "acciones previas o de resultado incierto. El contenido de la propuesta sigue siendo contexto, no evidencia de éxito.")
    sources = [(assistant_index, assistant, proposal)]
    if objective_row:
        sources.insert(0, objective_row)
    return {**result, "resolved_task": "\n\n".join(parts), "status": "resolved",
            "sources": [{"role": row.get("role"), "message_id": row.get("id") or row.get("message_id"),
                         "history_index": index, "sha256": hashlib.sha256(content.encode()).hexdigest()}
                        for index, row, content in sources]}


def specialization_matches(candidate: dict, task: str) -> bool:
    """A specialized persona needs positive task-domain evidence, not 'general'.

    This eligibility check does not choose a model or establish permission to
    run it. Unknown custom personas remain unavailable until classified.
    """
    keywords = candidate.get("task_keywords") or []
    custom = bool(candidate.get("agy_agent")) or "custom-agent" in (candidate.get("capabilities") or [])
    if not custom and not keywords:
        return True
    if not isinstance(keywords, list) or not keywords:
        return False
    text = _plain(task)
    # The observed incident profile is framework-specific. "WCAG" by itself
    # can describe a website/report and does not establish a Flutter task.
    if str(candidate.get("agy_agent") or "").casefold().startswith("flutter") and not re.search(r"\bflutter\b", text):
        return False
    return any(isinstance(keyword, str) and keyword.strip()
               and re.search(r"(?<!\w)" + re.escape(_plain(keyword)) + r"(?!\w)", text)
               for keyword in keywords)
