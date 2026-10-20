"""Cold read refresher. No vault writes, browser access, or console output."""
import json
from pathlib import Path
import sys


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
            if not cache.delivery_lease(job["project"], job["token"]):
                return 2
            try:
                bridge.flush(job["project"], max_items=2, new_only=True, background=True)
            finally:
                cache.delivery_lease(job["project"], job["token"], release=True)
        else:
            return 2
        return 0
    except Exception:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
