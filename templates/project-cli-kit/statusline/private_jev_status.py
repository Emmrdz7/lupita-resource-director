"""Read-only project footer: authority, teacher evidence and owner quotas."""
from __future__ import annotations


def local_usage_for_footer(local_usage, project, formatter):
    """Adapt telemetry schema instead of silently reading a global ledger."""
    row = local_usage if isinstance(local_usage, dict) else {}
    if row.get("project") != project or row.get("available") is not True:
        return {}
    return {"schema": 1, "project": project, "attempts": row.get("calls"),
            "responses": row.get("successes"), "missing_usage": row.get("calls_without_token_usage"),
            "tokens": row.get("reported_total_tokens"),
            "last_call": formatter.timestamp(row.get("last_call_at"))}


def director_evidence(config, evidence):
    config = config if isinstance(config, dict) else {}
    evidence = evidence if isinstance(evidence, dict) else {}
    active = (config.get("enabled") is True and config.get("authority") == "jev"
              and config.get("programmatic_mode") == "shadow"
              and config.get("automatic_promotion") is False)
    if not active:
        return None, None

    def count(key):
        value = evidence.get(key)
        return str(value) if type(value) is int and value >= 0 else "sin lectura"

    authority = ("JEV: DIRECTOR AI | decisiones " + count("decisions")
                 + " | selecciones " + count("selected") + " | resultados " + count("outcomes"))
    shadow = ("PROGRAMATICO: SHADOW | ejemplos " + count("learning_examples")
              + " (decisiones seleccionadas de este proyecto) | resultados aprendidos " + count("learning_feedback")
              + " | predicciones aprendidas " + count("learned_shadow_predictions")
              + " | sin relevo automatico")
    return authority, shadow


def render_scoped_footer(formatter, project, local_usage, payload, usage, cache,
                         remote, bridge, *, jev, obsidian, jev_usage=None,
                         director_config=None, director_summary=None, **_):
    """No provider calls, no mutations, and config never invents decisions."""
    authority, shadow = director_evidence(director_config, director_summary)
    rendered = formatter.render_footer(
        payload, usage, cache, remote, bridge, project=project,
        jev=authority or jev, obsidian=obsidian, jev_usage=jev_usage,
        jev_local_usage=local_usage_for_footer(local_usage, project, formatter))
    if shadow:
        lines = rendered.splitlines()
        position = next((i for i, line in enumerate(lines)
                         if "OBSIDIAN" in formatter.ANSI_RE.sub("", line)), len(lines))
        lines.insert(position, shadow)
        rendered = "\n".join(lines)
    return rendered
