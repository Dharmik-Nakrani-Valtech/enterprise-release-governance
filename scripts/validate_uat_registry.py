#!/usr/bin/env python3
"""Validate the centralized UAT registry (schema, semantics, conflicts, append-only history).

Usage:
    python scripts/validate_uat_registry.py [--registry release-data/uat-registry.json]
        [--baseline previous-registry.json]   # enforce append-only vs. the base branch
        [--submitter <github-login>]           # segregation of duties for new entries
        [--approvers release-data/uat-approvers.json]  # who may record UAT decisions, per feature
        [--audit-file audit/out/uat.jsonl] [--output result.json]

Exit codes: 0 valid, 1 invalid, 2 file missing/corrupt, 3 mandatory audit failed.
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    DEFAULT_REGISTRY, EXIT_AUDIT_FAILURE, EXIT_OK, EXIT_USAGE_OR_INFRA, EXIT_VALIDATION_FAILED,
    REGISTRY_SCHEMA, AuditError, AuditLogger, DataLoadError, ValidationResult, annotate,
    canonical_json, iso, load_json_file, parse_timestamp, schema_errors, utc_now, write_json,
)

PASSED, FAILED, PENDING, REVOKED = "PASSED", "FAILED", "PENDING", "REVOKED"
# When two decisions are equally recent, the most restrictive wins (fail closed).
RESTRICTIVENESS = {REVOKED: 3, FAILED: 2, PENDING: 1, PASSED: 0}
CLOCK_SKEW_SECONDS = 300


def _ts(entry: dict[str, Any]):
    try:
        return parse_timestamp(entry.get("timestamp"))
    except (ValueError, TypeError):
        return None


def entries_for(registry: dict[str, Any], feature_id: str, version: str | None = None) -> list[dict[str, Any]]:
    selected = [e for e in registry.get("entries", [])
                if e.get("feature_id") == feature_id and (version is None or e.get("version") == version)]
    return sorted(selected, key=lambda e: (_ts(e) is not None, _ts(e) or 0, RESTRICTIVENESS.get(e.get("status"), 9)))


def effective_entry(registry: dict[str, Any], feature_id: str, version: str | None = None) -> dict[str, Any] | None:
    """Latest decision for a feature (optionally a specific version).

    Ties on timestamp resolve to the most restrictive status; a REVOKED entry
    for a version always wins over an older PASSED entry.
    """
    selected = entries_for(registry, feature_id, version)
    return selected[-1] if selected else None


def validate_registry_data(raw: Any, *, baseline: dict[str, Any] | None = None, submitter: str | None = None,
                           schema_path: Path = REGISTRY_SCHEMA) -> ValidationResult:
    result = ValidationResult()
    if not isinstance(raw, dict):
        result.error("STRUCTURE: registry root must be an object")
        return result
    for message in schema_errors(raw, schema_path):
        result.error(message)

    entries = [e for e in raw.get("entries", []) if isinstance(e, dict)]
    now = utc_now()

    # Unique entry ids
    ids: dict[str, int] = defaultdict(int)
    for entry in entries:
        ids[entry.get("entry_id")] += 1
    for entry_id, count in ids.items():
        if count > 1:
            result.error(f"DUPLICATE: entry_id {entry_id} appears {count} times")

    # Timestamps
    latest_ts = None
    for entry in entries:
        ts = _ts(entry)
        if ts is None:
            result.error(f"TIMESTAMP: {entry.get('entry_id')} has invalid/naive timestamp {entry.get('timestamp')!r}")
            continue
        if (ts - now).total_seconds() > CLOCK_SKEW_SECONDS:
            result.error(f"TIMESTAMP: {entry.get('entry_id')} timestamp {entry.get('timestamp')} is in the future")
        latest_ts = ts if latest_ts is None or ts > latest_ts else latest_ts
        if entry.get("valid_until"):
            try:
                if parse_timestamp(entry["valid_until"]) <= ts:
                    result.error(f"TIMESTAMP: {entry.get('entry_id')} valid_until precedes timestamp")
            except ValueError as exc:
                result.error(f"TIMESTAMP: {entry.get('entry_id')} valid_until invalid: {exc}")
    try:
        updated = parse_timestamp(raw.get("updated_at"))
        if latest_ts and updated < latest_ts:
            result.warn("TIMESTAMP: updated_at is older than the newest entry")
    except (ValueError, TypeError) as exc:
        result.error(f"TIMESTAMP: updated_at invalid: {exc}")

    # Conflicts per feature/version
    by_version: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        by_version[(entry.get("feature_id"), entry.get("version"))].append(entry)
    for (fid, version), group in by_version.items():
        passed_shas = {e.get("commit_sha") for e in group if e.get("status") == PASSED}
        if len(passed_shas) > 1:
            result.error(f"CONFLICT: {fid} {version} PASSED for multiple commits {sorted(passed_shas)}; "
                         "a version must map to exactly one commit")
        branches = {e.get("branch") for e in group}
        if len(branches) > 1:
            result.error(f"CONFLICT: {fid} {version} recorded on multiple branches {sorted(branches)}")
        by_ts: dict[Any, set] = defaultdict(set)
        for e in group:
            if _ts(e):
                by_ts[_ts(e)].add(e.get("status"))
        for ts, statuses in by_ts.items():
            if len(statuses) > 1:
                result.error(f"CONFLICT: {fid} {version} has contradictory statuses {sorted(statuses)} at the same timestamp")

    # Feature -> branch consistency
    feature_branches: dict[str, set] = defaultdict(set)
    for entry in entries:
        feature_branches[entry.get("feature_id")].add(entry.get("branch"))
    for fid, branches in feature_branches.items():
        if len(branches) > 1:
            result.warn(f"BRANCH: feature {fid} spans branches {sorted(b for b in branches if b)} (re-created branch?)")

    # Supersedes references
    known = set(ids)
    for entry in entries:
        ref = entry.get("supersedes")
        if ref and ref not in known:
            result.error(f"REFERENCE: {entry.get('entry_id')} supersedes unknown entry {ref}")
        if ref == entry.get("entry_id"):
            result.error(f"REFERENCE: {entry.get('entry_id')} supersedes itself")

    # Append-only history vs. baseline (protects against rewriting past approvals)
    if baseline is not None:
        current = {e.get("entry_id"): e for e in entries}
        baseline_entries = [e for e in baseline.get("entries", []) if isinstance(e, dict)]
        # Latest recorded decision time per feature in the baseline. Ordering only matters within a
        # feature (the effective decision is the latest one for that feature/version), so entries from
        # parallel release branches for OTHER features are not treated as back-dated.
        baseline_max: dict[str, Any] = {}
        for e in baseline_entries:
            t = _ts(e)
            fid = e.get("feature_id")
            if t and (fid not in baseline_max or t > baseline_max[fid]):
                baseline_max[fid] = t
        for old in baseline_entries:
            new = current.get(old.get("entry_id"))
            if new is None:
                result.error(f"HISTORY: entry {old.get('entry_id')} was deleted (registry is append-only)")
            elif canonical_json(new) != canonical_json(old):
                result.error(f"HISTORY: entry {old.get('entry_id')} was modified (registry is append-only; add a new entry instead)")
        baseline_ids = {e.get("entry_id") for e in baseline_entries}
        for entry in entries:
            if entry.get("entry_id") in baseline_ids:
                continue
            ts = _ts(entry)
            feature_max = baseline_max.get(entry.get("feature_id"))
            if feature_max and ts and ts < feature_max:
                # Error, not warning: the effective decision is the LATEST timestamp, so a back-dated
                # REVOKED/FAILED entry would silently lose to an existing PASSED (revocation ignored),
                # and a back-dated PASSED could be slipped in "before" a known failure.
                result.error(f"HISTORY: new entry {entry.get('entry_id')} for {entry.get('feature_id')} is back-dated "
                             f"({entry.get('timestamp')}) before that feature's latest recorded decision "
                             f"({iso(feature_max)}); record decisions with the current time")
            if submitter and str(entry.get("approver", {}).get("id", "")).lower() == submitter.lower():
                result.error(f"SEGREGATION: {submitter} submitted entry {entry.get('entry_id')} naming themselves as approver")
    elif submitter:
        result.warn("SEGREGATION: --submitter given without --baseline; cannot identify new entries")

    return result


def validate_approvers_data(raw: Any) -> tuple[ValidationResult, dict[str, dict[str, Any]]]:
    """Validate the approver allow-list and index it by approver id (lower-case)."""
    result = ValidationResult()
    index: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict) or not isinstance(raw.get("approvers"), list) or not raw["approvers"]:
        result.error("APPROVERS: file must be an object with a non-empty 'approvers' list")
        return result, index
    for number, item in enumerate(raw["approvers"], start=1):
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or len(item["id"]) < 2:
            result.error(f"APPROVERS: entry #{number} needs a string 'id'")
            continue
        features = item.get("features")
        if not isinstance(features, list) or not features or not all(isinstance(f, str) for f in features):
            result.error(f"APPROVERS: {item['id']} needs a non-empty 'features' list (feature ids or '*')")
            continue
        key = item["id"].lower()
        if key in index:
            result.error(f"APPROVERS: {item['id']} listed more than once")
            continue
        index[key] = {"id": item["id"], "features": set(features), "active": item.get("active", True) is not False}
    return result, index


def load_approvers(path: Path) -> tuple[ValidationResult, dict[str, dict[str, Any]]]:
    try:
        raw = load_json_file(path)
    except DataLoadError as exc:
        result = ValidationResult()
        result.error(f"LOAD: approver allow-list unusable: {exc}")
        return result, {}
    return validate_approvers_data(raw)


def approver_problem(approvers: dict[str, dict[str, Any]], approver_id: str, feature_id: str,
                     *, require_active: bool) -> str | None:
    """Return why `approver_id` may not decide on `feature_id`, or None when authorised."""
    record = approvers.get(str(approver_id or "").lower())
    if record is None:
        return f"approver '{approver_id}' is not in the UAT approver allow-list"
    if "*" not in record["features"] and feature_id not in record["features"]:
        return f"approver '{approver_id}' is not authorised for feature {feature_id}"
    if require_active and not record["active"]:
        return f"approver '{approver_id}' is inactive and cannot record new decisions"
    return None


def check_entry_approvers(entries: list[dict[str, Any]], approvers: dict[str, dict[str, Any]],
                          result: ValidationResult) -> None:
    """Every NEW decision must name an active approver authorised for that feature.

    PENDING entries only open a UAT cycle and are exempt.
    """
    for entry in entries:
        if entry.get("status") == PENDING:
            continue
        problem = approver_problem(approvers, (entry.get("approver") or {}).get("id"), entry.get("feature_id"),
                                   require_active=True)
        if problem:
            result.error(f"APPROVER: {entry.get('entry_id')}: {problem}")


def load_and_validate_registry(path: Path, *, baseline_path: Path | None = None, submitter: str | None = None,
                               schema_path: Path = REGISTRY_SCHEMA, approvers_path: Path | None = None,
                               ) -> tuple[ValidationResult, dict[str, Any] | None]:
    result = ValidationResult()
    try:
        raw = load_json_file(path)
    except DataLoadError as exc:
        result.error(f"LOAD: {exc}")
        return result, None
    baseline = None
    if baseline_path is not None:
        try:
            baseline = load_json_file(baseline_path)
        except DataLoadError as exc:
            result.error(f"LOAD: baseline registry unusable: {exc}")
    result.extend(validate_registry_data(raw, baseline=baseline, submitter=submitter, schema_path=schema_path))
    if approvers_path is not None and isinstance(raw, dict):
        approvers_result, approvers = load_approvers(approvers_path)
        result.extend(approvers_result)
        if approvers:
            baseline_ids = {e.get("entry_id") for e in (baseline or {}).get("entries", []) if isinstance(e, dict)}
            # With a baseline only the newly added entries are checked (an approver who later leaves does
            # not invalidate history; revoke with a REVOKED entry instead). Without one, check everything.
            new_entries = [e for e in raw.get("entries", []) if isinstance(e, dict)
                           and e.get("entry_id") not in baseline_ids]
            check_entry_approvers(new_entries, approvers, result)
    return result, raw if isinstance(raw, dict) else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--schema", type=Path, default=REGISTRY_SCHEMA)
    parser.add_argument("--baseline", type=Path, help="registry from the target branch, for append-only enforcement")
    parser.add_argument("--submitter", help="login of the person proposing the change")
    parser.add_argument("--approvers", type=Path,
                        help="approver allow-list (release-data/uat-approvers.json); new decisions must name "
                             "an active approver authorised for the feature")
    parser.add_argument("--audit-file", type=Path)
    parser.add_argument("--audit-required", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    if not args.registry.exists():
        annotate("error", f"UAT registry not found: {args.registry}")
        return EXIT_USAGE_OR_INFRA
    baseline = args.baseline if args.baseline and args.baseline.exists() else None
    if args.baseline and baseline is None:
        annotate("warning", f"Baseline {args.baseline} not found (new registry?); append-only check skipped")

    result, registry = load_and_validate_registry(args.registry, baseline_path=baseline,
                                                  submitter=args.submitter, schema_path=args.schema,
                                                  approvers_path=args.approvers)
    try:
        audit = AuditLogger(args.audit_file, required=args.audit_required, source="validate_uat_registry")
        audit.log("UAT_REGISTRY_VALIDATION", "PASSED" if result.valid else "FAILED",
                  details={"registry": str(args.registry), "entries": len((registry or {}).get("entries", [])),
                           **result.to_dict()})
    except AuditError as exc:
        annotate("error", f"AUDIT FAILURE: {exc}")
        return EXIT_AUDIT_FAILURE

    for warning in result.warnings:
        annotate("warning", warning)
    for error in result.errors:
        annotate("error", error)
    if args.output:
        write_json(args.output, result.to_dict())

    if result.valid:
        print(f"UAT registry VALID: {args.registry} ({len(registry.get('entries', []))} entries)")
        return EXIT_OK
    print(f"UAT registry INVALID: {len(result.errors)} error(s)")
    return EXIT_USAGE_OR_INFRA if any(e.startswith("LOAD:") for e in result.errors) else EXIT_VALIDATION_FAILED


if __name__ == "__main__":
    sys.exit(main())
