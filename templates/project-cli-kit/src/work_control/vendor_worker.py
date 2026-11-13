"""Stdin-only read-only vendor worker; launcher controls final destination."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import control_root, is_within
from .vendor_runtime import MAX_INPUT_BYTES, VendorError, run_request


def write_final(path: str, text: str) -> None:
    target = Path(path).resolve()
    root = (control_root() / "results").resolve()
    if not is_within(target, root) or target.name != "final.txt" or not target.parent.is_dir():
        raise VendorError("unsafe_vendor_final_path")
    target.write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--final-output", required=True)
    options = parser.parse_args(argv)
    output = {}
    try:
        # Validate destination before any reserve or provider request.
        target = Path(options.final_output).resolve()
        if not is_within(target, control_root() / "results") or target.name != "final.txt" or not target.parent.is_dir():
            raise VendorError("unsafe_vendor_final_path")
        raw = sys.stdin.read(MAX_INPUT_BYTES * 7 + 4096)
        if len(raw.encode("utf-8")) > MAX_INPUT_BYTES * 7:
            raise VendorError("worker_request_too_large")
        payload = json.loads(raw)
        if not isinstance(payload, dict) or "qualification_probe" in payload:
            raise VendorError("worker_qualification_bypass_rejected")
        result = run_request(payload)
        write_final(options.final_output, result.pop("final_text"))
        output = result
        code = 0
    except Exception as exc:
        output = {"ok": False, "status": exc.code if isinstance(exc, VendorError) else "vendor_worker_unavailable", "read_only": True}
        code = 1
    sys.stdout.write(json.dumps(output, ensure_ascii=False, allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
