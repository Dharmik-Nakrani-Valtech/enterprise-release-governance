#!/usr/bin/env python3
"""Validate the centralized release manifest (schema + semantic rules).

Usage:
    python scripts/validate_manifest.py [--manifest release-data/release-manifest.yaml]
                                        [--audit-file audit/out/manifest.jsonl] [--output result.json]

Exit codes: 0 valid, 1 invalid, 2 file missing/corrupt, 3 mandatory audit failed.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    DEFAULT_MANIFEST, EXIT_AUDIT_FAILURE, EXIT_OK, EXIT_USAGE_OR_INFRA, EXIT_VALIDATION_FAILED,
    MANIFEST_SCHEMA, AuditError, AuditLogger, DataLoadError, ValidationResult, annotate,
    STAGE_RELEASE_GLOB, load_yaml_file, parse_timestamp, release_base_branch, release_name_problem, schema_errors,
    utc_now, write_json,
)

CLOCK_SKEW_SECONDS = 300


def normalize_features(items: Any) -> list[dict[str, Any]]:
    """Accept the short form (`- PAYMENT`) and the full object form."""
    normalized = []
    for item in items or []:
        if isinstance(item, str):
            normalized.append({"id": item})
        elif isinstance(item, dict):
            normalized.append(dict(item))
    return normalized


def normalize_manifest(data: dict[str, Any]) -> dict[str, Any]:
    result = dict(data)
    result["approved_features"] = normalize_features(data.get("approved_features"))
    result["rejected_features"] = normalize_features(data.get("rejected_features"))
    # stage is the base of an RS release, so it is foreign only to Production releases.
    result.setdefault("integration_branches", [b for b in ("test", "stage") if b != data.get("base_branch")])
    result.setdefault("integration_branch_patterns", [STAGE_RELEASE_GLOB])
    result.setdefault("uat_branches", ["stage", STAGE_RELEASE_GLOB])
    result.setdefault("strict_merges", True)
    return result


def validate_manifest_data(raw: Any, schema_path: Path = MANIFEST_SCHEMA) -> tuple[ValidationResult, dict[str, Any] | None]:
    result = ValidationResult()
    if not isinstance(raw, dict):
        result.error("STRUCTURE: manifest root must be a mapping")
        return result, None

    for message in schema_errors(raw, schema_path):
        result.error(message)

    manifest = normalize_manifest(raw)
    approved_ids = [f.get("id") for f in manifest["approved_features"]]
    rejected_ids = [f.get("id") for f in manifest["rejected_features"]]

    for label, ids in (("approved_features", approved_ids), ("rejected_features", rejected_ids)):
        seen = set()
        for fid in ids:
            if fid in seen:
                result.error(f"DUPLICATE: feature '{fid}' listed more than once in {label}")
            seen.add(fid)

    for fid in sorted(set(approved_ids) & set(rejected_ids)):
        result.error(f"CONFLICT: feature '{fid}' is both approved and rejected")

    base = manifest.get("base_branch")
    integration = manifest.get("integration_branches") or []
    if base and base in integration:
        result.error(f"CONFLICT: base branch '{base}' cannot also be an integration branch")
    if manifest.get("release_branch") and base == manifest.get("release_branch"):
        result.error("CONFLICT: release_branch must differ from base_branch")
    release_id = manifest.get("release_id")
    if isinstance(release_id, str) and (problem := release_name_problem(release_id)):
        result.error(f"NAMING: {problem}")
    expected_base = release_base_branch(release_id) if isinstance(release_id, str) else None
    if expected_base and base and base != expected_base:
        result.error(f"BASE: {release_id} is cut from '{expected_base}' (RS releases from stage, RP releases from "
                     f"main); base_branch is '{base}'")
    if release_id and manifest.get("release_branch") and manifest["release_branch"] != release_id:
        result.error(f"NAMING: release_branch '{manifest['release_branch']}' must equal release_id '{release_id}' "
                     "(Stage releases are branch RSDDMMYYYY, Production releases RPDDMMYYYY)")
    if manifest.get("release_branch") and manifest["release_branch"] in integration:
        result.error("CONFLICT: release_branch cannot be listed as an integration branch")
    if manifest.get("strict_merges") is False:
        result.warn("CONFIG: strict_merges is false - merge commits that add content beyond their parents only warn")
    if not integration:
        result.warn("CONFIG: no integration_branches declared; foreign test artifact detection is disabled")

    created_at = manifest.get("created_at")
    if created_at is not None:
        try:
            ts = parse_timestamp(created_at)
            if (ts - utc_now()).total_seconds() > CLOCK_SKEW_SECONDS:
                result.error(f"TIMESTAMP: created_at {created_at} is in the future")
        except ValueError as exc:
            result.error(f"TIMESTAMP: created_at invalid: {exc}")

    for feature in manifest["approved_features"]:
        if "commit_sha" not in feature:
            result.warn(f"PINNING: approved feature '{feature.get('id')}' has no commit_sha; the UAT registry SHA will be used")

    return result, manifest


def load_and_validate_manifest(path: Path, schema_path: Path = MANIFEST_SCHEMA) -> tuple[ValidationResult, dict[str, Any] | None]:
    try:
        raw = load_yaml_file(path)
    except DataLoadError as exc:
        result = ValidationResult()
        result.error(f"LOAD: {exc}")
        return result, None
    return validate_manifest_data(raw, schema_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--schema", type=Path, default=MANIFEST_SCHEMA)
    parser.add_argument("--audit-file", type=Path)
    parser.add_argument("--audit-required", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    if not args.manifest.exists():
        annotate("error", f"Manifest not found: {args.manifest}")
        return EXIT_USAGE_OR_INFRA

    result, manifest = load_and_validate_manifest(args.manifest, args.schema)
    release_id = (manifest or {}).get("release_id")

    try:
        audit = AuditLogger(args.audit_file, required=args.audit_required, source="validate_manifest")
        audit.log("MANIFEST_VALIDATION", "PASSED" if result.valid else "FAILED", release=release_id,
                  details={"manifest": str(args.manifest), **result.to_dict()})
    except AuditError as exc:
        annotate("error", f"AUDIT FAILURE: {exc}")
        return EXIT_AUDIT_FAILURE

    for warning in result.warnings:
        annotate("warning", warning)
    for error in result.errors:
        annotate("error", error)
    if args.output:
        write_json(args.output, {"release_id": release_id, **result.to_dict()})

    if result.valid:
        print(f"Manifest VALID: {args.manifest} (release {release_id})")
        return EXIT_OK
    corrupt = any(e.startswith("LOAD:") for e in result.errors)
    print(f"Manifest INVALID: {len(result.errors)} error(s)")
    return EXIT_USAGE_OR_INFRA if corrupt else EXIT_VALIDATION_FAILED


if __name__ == "__main__":
    sys.exit(main())
