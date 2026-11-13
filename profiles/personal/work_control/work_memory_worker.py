"""One bounded SDK connection; all vault access happens in the MCP server."""
from __future__ import annotations
import json
import os
from pathlib import Path
import sys
from datetime import datetime
import hashlib
import math
import re

ALLOWED = {"memory_health", "read_project_state", "search_memory", "get_memory_fragment", "update_project_state", "update_project_tasks", "record_project_decision", "create_handoff", "upsert_project_knowledge"}
PROJECTS = set()  # Populated only from this release's sealed private descriptor.
# Public MCP _default_project_files()/UTF-8 newline contract. A bootstrap
# conflict may only adopt this exact empty document, never arbitrary content.
EMPTY_KNOWLEDGE_REVISION = hashlib.sha256(
    b"# Knowledge\n\nStable project knowledge only.\n"
).hexdigest()


def allowed_call(call: dict) -> bool:
    if not isinstance(call, dict) or call.get("tool") not in ALLOWED or not isinstance(call.get("arguments"), dict):
        return False
    a = call["arguments"]
    if call["tool"] == "memory_health":
        return not a
    if call["tool"] == "get_memory_fragment":
        path = a.get("path", "")
        return any(path in {f"projects/{p}/{n}" for n in ("STATE.md", "TASKS.md", "DECISIONS.md", "KNOWLEDGE.md")} or path == f"handoffs/{p}.md" for p in PROJECTS)
    return a.get("project") in PROJECTS


def unpack(result) -> dict:
    if result.is_error:
        text = " ".join(getattr(c, "text", "") for c in result.content)
        category = "conflict" if "Revision conflict" in text else "missing" if "Memory file does not exist" in text else "rejected"
        return {"ok": False, "category": category}
    return {"ok": True, "data": result.structured_content} if isinstance(result.structured_content, dict) else {"ok": False, "category": "unavailable"}


async def deliver(client, job: dict) -> dict:
    # Imported sibling contains pure normalization/hash helpers, not vault I/O.
    from obsidian_bridge import _canonical_snapshot, KINDS
    kind, args, path = job["kind"], dict(job["arguments"]), job["path"]
    read_args = {"path": path, "max_chars": 1400}
    if kind == "knowledge":
        read_args["query"] = args["topic"]
    read = unpack(await client.call_tool("get_memory_fragment", read_args))
    if read.get("ok") is True:
        data = read["data"]
        if data.get("path") != path:
            return {"phase": "blocked", "category": "scope_mismatch"}
        current = data.get("revision")
        fragments = data.get("fragments", [])
        text = data.get("content", "") + "\n".join(f.get("content", "") for f in fragments if f.get("heading", args.get("topic")) == args.get("topic"))
    elif read.get("category") == "missing":
        current, text = "missing", ""
    else:
        return {"phase": "pending", "category": "memory_unavailable"}
    canonical = _canonical_snapshot(kind, args)
    if canonical and hashlib.sha256(canonical.encode()).hexdigest() == current:
        return {"phase": "delivered", "base_revision": current}
    if kind == "knowledge":
        marker = re.search(r"^AI-Control receipt: ([0-9a-f]{64})$", args["knowledge"], re.M).group(1)
        if "AI-Control receipt: " + marker in text:
            return {"phase": "delivered", "base_revision": current}
        source = datetime.fromisoformat(re.search(r"^Source updated UTC: ([^\n]+)$", args["knowledge"], re.M).group(1).replace("Z", "+00:00"))
        remote_dates = re.findall(r"Source updated UTC: ([^\n]+)", text)
        if job.get("newer_local") or any(datetime.fromisoformat(t.replace("Z", "+00:00")) > source for t in remote_dates):
            return {"phase": "superseded", "base_revision": current}
        if (text.strip() and not remote_dates and job.get("base_revision") is None
                and current != EMPTY_KNOWLEDGE_REVISION):
            # A manually maintained reserved topic without a known base cannot
            # be replaced merely by discovering its latest revision now. The
            # exact public empty template contains no maintained topic data.
            return {"phase": "blocked", "category": "revision_conflict", "base_revision": current}
    base = job.get("base_revision")
    fresh_knowledge = kind == "knowledge" and base is None and current == "missing"
    if kind in {"knowledge", "checkpoint", "handoff", "task"}:
        if base is not None and base != current:
            return {"phase": "blocked", "category": "revision_conflict", "base_revision": base}
        base = current
        args["expected_revision"] = current
    write = unpack(await client.call_tool(KINDS[kind], args))
    if fresh_knowledge and write.get("ok") is not True and write.get("category") == "conflict":
        # upsert initializes missing project templates before checking CAS.
        # Reconcile only that empty template, within this same bounded session.
        # Explicit revisions and every other conflict keep the normal guard.
        bootstrap = unpack(await client.call_tool("get_memory_fragment", read_args))
        if bootstrap.get("ok") is True:
            data = bootstrap["data"]
            if data.get("path") != path:
                return {"phase": "blocked", "category": "scope_mismatch", "base_revision": base}
            if data.get("revision") == EMPTY_KNOWLEDGE_REVISION:
                base = EMPTY_KNOWLEDGE_REVISION
                args["expected_revision"] = base
                write = unpack(await client.call_tool(KINDS[kind], args))
    if write.get("ok") is not True:
        category = write.get("category")
        return {"phase": "blocked" if category in {"conflict", "rejected"} else "pending", "category": "revision_conflict" if category == "conflict" else "summary_rejected" if category == "rejected" else "memory_unavailable", "base_revision": base}
    if write["data"].get("project") != args["project"]:
        return {"phase": "blocked", "category": "scope_mismatch", "base_revision": base}
    return {"phase": "delivered", "base_revision": base}


def timeout_seconds(request: dict) -> float:
    """Independent SDK cap, even if its caller submits an excessive budget."""
    seconds = float(request.get("timeout_seconds", 1.8))
    if not math.isfinite(seconds):
        raise ValueError("invalid_timeout")
    cap = 6.0 if request.get("background") is True else 2.7
    return max(0.2, min(seconds, cap))


async def run(request: dict) -> list[dict]:
    from mcp import Client, StdioServerParameters
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP") if k in os.environ}
    env.update(WORK_MEMORY_VAULT=request["vault"], PYTHONUTF8="1")
    parameters = StdioServerParameters(command=request["python"], args=[request["server"]], cwd=str(Path(request["server"]).parent), env=env)
    results = []
    import anyio
    with anyio.fail_after(max(0.1, timeout_seconds(request) - 0.15)):
        async with Client(parameters) as client:
            if request.get("operation") == "deliver":
                return [{"ok": True, "data": await deliver(client, request["delivery"])}]
            for call in request["calls"]:
                result = await client.call_tool(call["tool"], call["arguments"])
                results.append(unpack(result))
    return results


def main() -> None:
    calls = []
    try:
        raw = sys.stdin.read(65000)
        request = json.loads(raw)
        from project_binding import load_binding
        root, config_path = Path(request["control_root"]), Path(request["config_path"])
        settings = json.loads(config_path.read_text(encoding="utf-8-sig"))
        binding = load_binding(root, config_path, settings)
        if settings.get("enabled") is not True:
            raise ValueError("disabled_memory")
        for key in ("python", "server", "vault"):
            if request.get(key) != settings.get(key):
                raise ValueError("transport_mismatch")
        PROJECTS.clear()
        PROJECTS.add(binding["integration_contract"]["memory_namespace"])
        calls = request["calls"]
        if request.get("operation") == "deliver":
            from obsidian_bridge import KINDS
            job = request["delivery"]
            if job.get("kind") not in KINDS or not allowed_call({"tool": KINDS[job["kind"]], "arguments": job.get("arguments")}) or not allowed_call({"tool": "get_memory_fragment", "arguments": {"path": job.get("path")}}):
                raise ValueError("invalid_request")
            project = job["arguments"]["project"]
            names = {"knowledge": "KNOWLEDGE.md", "checkpoint": "STATE.md", "task": "TASKS.md", "decision": "DECISIONS.md"}
            expected_path = f"handoffs/{project}.md" if job["kind"] == "handoff" else f"projects/{project}/{names[job['kind']]}"
            if job["path"] != expected_path:
                raise ValueError("invalid_scope")
            calls = [{}]
        elif not isinstance(calls, list) or not 1 <= len(calls) <= 4 or not all(allowed_call(c) for c in calls):
            raise ValueError("invalid_request")
        for key in ("python", "server", "vault"):
            if not Path(request[key]).is_absolute():
                raise ValueError("invalid_path")
        import anyio
        output = anyio.run(run, request)
    except Exception:
        output = [{"ok": False, "category": "unavailable"} for _ in calls] if isinstance(calls, list) else []
    sys.stdout.write(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
