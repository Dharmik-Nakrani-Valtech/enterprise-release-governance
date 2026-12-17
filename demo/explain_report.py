#!/usr/bin/env python3
"""Print a release-validation report (validate_release.py --output) in plain language for a live demo.

    python ../tools/explain_report.py ../audit/release-bad.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

LABELS = {
    "rejected_included": "Code from a feature that is NOT approved (failed, revoked or pending UAT)",
    "test_artifacts_included": "Merges or temporary code that exist only on the test branch",
    "unattributed_commits": "Commits no UAT approval covers",
    "cherry_picks": "Rejected changes copied under a new commit ID",
    "manual_merge_resolutions": "Merges with hand-edited conflict resolutions",
}


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    print(f"Release {report.get('release_id')}: {report.get('status')}")
    for feature in report.get("features", []):
        if isinstance(feature, dict):
            approval = feature.get("approval") or {}
            detail = (f"UAT {approval.get('status')} by {approval.get('approver')} at commit "
                      f"{(approval.get('commit_sha') or '')[:10]}") if approval else ""
            print(f"  {feature.get('feature', ''):<10} {feature.get('version', ''):<7} "
                  f"{feature.get('decision', ''):<9} {detail}".rstrip())
    verification = report.get("verification") or {}
    proof = verification.get("proof") or {}
    if proof:
        print(f"\nRule checked : {proof.get('statement')}")
        print(f"Rule holds   : {proof.get('holds')}")
    for key, label in LABELS.items():
        items = (verification.get("findings") or {}).get(key)
        if not items:
            continue
        print(f"\n{label}:")
        groups = items.items() if isinstance(items, dict) else [("", items)]
        for owner, commits in groups:
            for c in commits if isinstance(commits, list) else [commits]:
                if isinstance(c, dict):
                    prefix = f"[{owner}] " if owner else ""
                    print(f"  - {prefix}{c.get('sha', '')[:10]}  {c.get('subject', '')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
