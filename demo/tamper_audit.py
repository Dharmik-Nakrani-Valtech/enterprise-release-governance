#!/usr/bin/env python3
"""DEMO ONLY: simulate an insider editing one audit record, to show tamper detection.

Writes a tampered COPY next to the original (the original is never changed):

    python ../tools/tamper_audit.py ../audit/demo.jsonl
    -> ../audit/tampered/demo.jsonl   (event 2's result changed)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    src = Path(sys.argv[1])
    lines = src.read_text(encoding="utf-8").splitlines()
    if len(lines) < 2:
        print("Need at least 2 audit events; run a validation with --audit-file first.", file=sys.stderr)
        return 2
    event = json.loads(lines[1])
    before = event.get("result")
    event["result"] = "APPROVED" if before != "APPROVED" else "PASSED"
    lines[1] = json.dumps(event)
    out_dir = src.parent / "tampered"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / src.name
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Tampered copy written to {out}: event 2 result '{before}' -> '{event['result']}'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
