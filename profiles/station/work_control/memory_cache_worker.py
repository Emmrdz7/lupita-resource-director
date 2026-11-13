"""Bounded MCP read/delivery worker. No direct vault I/O or console output."""
import json
from pathlib import Path
import sys


def deliver_pending(bridge, cache, job):
    """Drain a small completion burst without shrinking later MCP deadlines.

    A verified task can enqueue checkpoint, handoff and execution receipt in a
    burst. Each new-only delivery gets its own <=6s process deadline (<=18s for
    this detached batch). Attempted/uncertain older writes remain untouched.
    """
    project, token = job['project'], job['token']
    if not cache.delivery_lease(project, token):
        return 2
    try:
        for index in range(3):
            if not cache.delivery_lease(project, token):
                break
            outcome = bridge.flush(project, max_items=1, new_only=True, background=True,
                                   event_id=job.get('event_id') if index == 0 else None)
            # The count includes uncertain attempts, which are intentionally
            # not reselected. An empty queue needs no more process work.
            if not outcome.get('pending'):
                break
        return 0
    finally:
        cache.delivery_lease(project, token, release=True)


def main():
    try:
        job = json.loads(sys.stdin.buffer.read(12000))
        root = Path(job["root"])
        config = Path(job["config_path"])
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from work_control.obsidian_bridge import bridge_from_controller
        from work_control.memory_read_cache import settings_hash, ReadCache
        bridge = bridge_from_controller(control_root=root, config_path=config)
        if bridge._project(job["project"]) != job["project"]:
            return 2
        if settings_hash(bridge.settings) != job["settings_hash"]:
            return 2
        if job.get("operation") == "read":
            bridge.refresh_read(job["project"], query=job["query"], max_chars=job["max_chars"], _lease_token=job["token"], background=True)
        elif job.get("operation") == "delivery":
            cache = ReadCache(root, bridge.settings, config)
            return deliver_pending(bridge, cache, job)
        else:
            return 2
        return 0
    except Exception:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
