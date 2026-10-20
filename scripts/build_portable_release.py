"""Build from the explicit runtime/kit allowlist, never from live installations."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control.portable import main

if __name__ == "__main__":
    raise SystemExit(main(["build", "--repo", str(Path(__file__).resolve().parents[1]), *sys.argv[1:]]))
