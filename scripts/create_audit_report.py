#!/usr/bin/env python3
"""Consolidate hash-chained audit event files (JSONL) into a signed-off JSON audit report.

Usage:
    # consolidate all event files produced by a workflow run
    python scripts/create_audit_report.py --input audit/out --output audit/out/audit-report.json \
        [--release-id RP-2026-12-01] [--require-events]

    # record a manual governance action (e.g. an approved recovery)
    # In CI only; elsewhere use the Governance Record workflow (or --local-draft for a non-evidence draft)
    python scripts/create_audit_report.py --append audit/out/manual.jsonl --action RECOVERY_APPROVED \
        --result INFO --release-id RP-2026-12-01 --feature PAYMENT --details '{"ticket":"CHG-1"}'

Each report event contains: timestamp, user, feature, version, approval, release, action, result.
The report records a per-file integrity verdict; a broken hash chain fails the run (exit 3).

Exit codes: 0 ok, 2 input problem, 3 audit integrity failure.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    EXIT_AUDIT_FAILURE, EXIT_OK, EXIT_USAGE_OR_INFRA, AuditError, AuditLogger, annotate,
    canonical_json, current_actor, iso, run_context, sha256_text, utc_now, verify_chain, write_json,
    write_step_summary,
)

REPORT_FIELDS = ("timestamp", "user", "feature", "version", "approval", "release", "action", "result")


def read_event_file(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    events, problems = [], []
    try:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                problems.append(f"{path.name}:{number}: unparseable event ({exc.msg}) - possible partial write")
    except OSError as exc:
        problems.append(f"{path}: unreadable ({exc})")
    problems += [f"{path.name}: {p}" for p in verify_chain(events)]
    return events, problems


def collect_inputs(inputs: list[Path]) -> list[Path]:
    files: list[Path] = []
    for item in inputs:
        if item.is_dir():
            files.extend(sorted(item.rglob("*.jsonl")))
        elif item.exists():
            files.append(item)
    return files


def build_report(files: list[Path], release_id: str | None = None) -> dict[str, Any]:
    all_events: list[dict[str, Any]] = []
    integrity: list[dict[str, Any]] = []
    for path in files:
        events, problems = read_event_file(path)
        integrity.append({"file": path.name, "events": len(events), "chain_valid": not problems,
                          "problems": problems,
                          "head_hash": events[-1].get("hash") if events else None})
        for event in events:
            event = dict(event)
            event["_source_file"] = path.name
            all_events.append(event)
    if release_id:
        all_events = [e for e in all_events if e.get("release") in (release_id, None)]
    all_events.sort(key=lambda e: (e.get("timestamp", ""), e.get("_source_file", ""), e.get("sequence", 0)))

    blocked = [e for e in all_events if e.get("result") in ("BLOCKED", "FAILED")]
    releases = sorted({e["release"] for e in all_events if e.get("release")})
    report_events = [{**{k: e.get(k) for k in REPORT_FIELDS},
                      "details": e.get("details", {}), "source": e.get("source"),
                      "context": e.get("context", {}), "hash": e.get("hash")} for e in all_events]
    report = {
        "report_type": "release-governance-audit",
        "report_version": "1.0",
        "generated_at": iso(utc_now()),
        "generated_by": current_actor(),
        "context": run_context(),
        "releases": releases,
        "summary": {
            "total_events": len(all_events),
            "by_action": dict(Counter(e.get("action") for e in all_events)),
            "by_result": dict(Counter(e.get("result") for e in all_events)),
            "blocking_events": len(blocked),
            "final_decision": _final_decision(all_events),
            "integrity_ok": all(i["chain_valid"] for i in integrity),
        },
        "integrity": integrity,
        "events": report_events,
    }
    report["report_sha256"] = sha256_text(canonical_json({k: v for k, v in report.items()}))
    return report


def _final_decision(events: list[dict[str, Any]]) -> str:
    decisions = [e for e in events if e.get("action") in ("RELEASE_APPROVED", "RELEASE_BLOCKED", "PRODUCTION_GATE")]
    if not decisions:
        return "NO_RELEASE_DECISION"
    if any(e.get("result") in ("BLOCKED", "FAILED") for e in decisions):
        return "BLOCKED"
    return decisions[-1].get("result", "UNKNOWN")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", type=Path, action="append", default=[], help="JSONL file or directory")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--release-id")
    parser.add_argument("--require-events", action="store_true", help="fail if no audit events were found")
    parser.add_argument("--append", type=Path, help="append a single manual event to this JSONL file")
    parser.add_argument("--action")
    parser.add_argument("--result", default="INFO")
    parser.add_argument("--feature")
    parser.add_argument("--version")
    parser.add_argument("--details", default="{}")
    parser.add_argument("--local-draft", action="store_true",
                        help="outside CI: write a draft marked local_draft=true (never evidence)")
    args = parser.parse_args(argv)

    if args.append:
        if not args.action:
            parser.error("--append requires --action")
        in_ci = os.environ.get("GITHUB_ACTIONS") == "true"
        if not in_ci and not args.local_draft:
            # Task 7: a governance decision written to a file in one clone exists nowhere else.
            annotate("error", "LOCAL_ONLY: manual governance events must be recorded centrally - run the "
                              "'Governance Record' workflow (gh workflow run governance-record.yml -f action=... "
                              "-f release_id=... -f details='{...}'), or pass --local-draft for a non-evidence draft")
            return EXIT_USAGE_OR_INFRA
        try:
            details = json.loads(args.details)
            if not isinstance(details, dict):
                raise json.JSONDecodeError("details must be a JSON object", args.details, 0)
            if not in_ci:
                details["local_draft"] = True
            AuditLogger(args.append, required=True, source="manual").log(
                args.action, args.result, feature=args.feature, version=args.version,
                release=args.release_id, details=details)
        except (json.JSONDecodeError, AuditError) as exc:
            annotate("error", f"cannot append audit event: {exc}")
            return EXIT_AUDIT_FAILURE
        print(f"Appended {args.action} to {args.append}")
        return EXIT_OK

    files = collect_inputs(args.input or [Path("audit/out")])
    if not files and args.require_events:
        annotate("error", "AUDIT FAILURE: no audit event files found - partial execution suspected")
        return EXIT_AUDIT_FAILURE
    report = build_report(files, args.release_id)
    if args.output:
        try:
            write_json(args.output, report)
        except OSError as exc:
            annotate("error", f"AUDIT FAILURE: cannot write report: {exc}")
            return EXIT_AUDIT_FAILURE
    summary = report["summary"]
    write_step_summary(f"## Audit report\n- events: {summary['total_events']}\n"
                       f"- final decision: **{summary['final_decision']}**\n"
                       f"- integrity ok: **{summary['integrity_ok']}**\n"
                       f"- report sha256: `{report['report_sha256']}`")
    print(json.dumps(summary, indent=2))
    if not summary["integrity_ok"]:
        for item in report["integrity"]:
            for problem in item["problems"]:
                annotate("error", f"AUDIT INTEGRITY: {problem}")
        return EXIT_AUDIT_FAILURE
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
