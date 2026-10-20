"""Project-scoped footer adapter; all provider balances remain owner-scoped."""


def render_scoped_footer(formatter, project, local_usage, payload, usage, cache,
                         remote, bridge, *, jev, obsidian, **_):
    """Use the established shared formatter without inventing project quotas."""
    rendered = formatter.render_footer(payload, usage, cache, remote, bridge,
                                       project=project, jev=jev,
                                       obsidian=obsidian)
    decisions = local_usage.get("calls") if isinstance(local_usage, dict) else None
    if type(decisions) is int and decisions >= 0:
        rendered += " | JEV LOCAL CALLS: " + str(decisions)
    return rendered
