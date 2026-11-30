#!/usr/bin/env python3
"""Release Validation Engine - the central, hook-independent release gate.

Checks (fail immediately on any error):
  1. Manifest is valid (schema + semantics)
  2. UAT registry is valid (schema + semantics + conflicts)
  3. Every approved feature exists in the registry          (UNKNOWN_FEATURE)
  4. Every approved feature version passed UAT              (MISSING_UAT / FAILED_UAT)
  5. Manifest and registry agree (SHA, branch, version)     (CONFLICT)
  6. No rejected feature is approved                         (REJECTED_FEATURE)
  7. Segregation of duties (release creator != UAT approver) (SEGREGATION)
  8. Optional --verify-git: commit-level proof via verify_release_contents.py

Usage:
    python scripts/validate_release.py --manifest release-data/release-manifest.yaml \
        --registry release-data/uat-registry.json \
        [--verify-git --repo . --base-ref origin/main --release-ref origin/release/RP-2026-12-01] \
        [--expected-release-branch release/RP-2026-12-01] \
        [--audit-file audit/out/release.jsonl --audit-required] [--output audit/out/release-validation.json]

Exit codes: 0 release approved, 1 release blocked, 2 infrastructure/data error, 3 audit failure.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    DEFAULT_MANIFEST, DEFAULT_REGISTRY, EXIT_AUDIT_FAILURE, EXIT_OK, EXIT_USAGE_OR_INFRA,
    EXIT_VALIDATION_FAILED, AuditError, AuditLogger, GitRepo, GovernanceError, ValidationResult,
    annotate, current_actor, iso, parse_timestamp, ref_candidates, run_context, sha256_file,
    utc_now, write_json, write_step_summary,
)
from validate_manifest import load_and_validate_manifest  # noqa: E402
from validate_uat_registry import FAILED, PASSED, REVOKED, effective_entry, entries_for, load_and_validate_registry  # noqa: E402
from verify_release_contents import FeatureRef, verify_release_contents  # noqa: E402


def _approval_summary(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    if not entry:
        return None
    return {"entry_id": entry.get("entry_id"), "status": entry.get("status"),
            "approver": entry.get("approver", {}).get("id"), "timestamp": entry.get("timestamp"),
            "commit_sha": entry.get("commit_sha")}


def cross_validate(manifest: dict[str, Any], registry: dict[str, Any], result: ValidationResult,
                   ) -> tuple[list[FeatureRef], list[FeatureRef], list[dict[str, Any]]]:
    """Validate manifest against registry; return (approved_refs, rejected_refs, decisions)."""
    now = utc_now()
    approved_refs: list[FeatureRef] = []
    rejected_refs: list[FeatureRef] = []
    decisions: list[dict[str, Any]] = []
    rejected_ids = {f["id"] for f in manifest["rejected_features"]}
    approved_ids = {f["id"] for f in manifest["approved_features"]}

    for feature in manifest["approved_features"]:
        fid, version = feature["id"], feature.get("version")
        decision = {"feature": fid, "version": version, "decision": "BLOCKED", "reasons": []}
        decisions.append(decision)

        def fail(code: str, message: str) -> None:
            result.error(f"{code}: {message}")
            decision["reasons"].append(code)

        if fid in rejected_ids:
            fail("REJECTED_FEATURE", f"{fid} is listed as rejected but also approved")
        history = entries_for(registry, fid)
        if not history:
            fail("UNKNOWN_FEATURE", f"{fid} does not exist in the UAT registry")
            continue
        entry = effective_entry(registry, fid, version) if version else effective_entry(registry, fid)
        if entry is None:
            fail("MISSING_UAT", f"{fid} {version} has no UAT record")
            continue
        version = version or entry.get("version")
        decision["version"] = version
        decision["approval"] = _approval_summary(entry)
        status = entry.get("status")
        if status != PASSED:
            fail("FAILED_UAT" if status in (FAILED, REVOKED) else "MISSING_UAT",
                 f"{fid} {version} UAT status is {status} (entry {entry.get('entry_id')})")
        if feature.get("commit_sha") and feature["commit_sha"] != entry.get("commit_sha"):
            fail("CONFLICT", f"{fid} {version} manifest commit {feature['commit_sha'][:12]} != "
                             f"UAT-approved commit {entry.get('commit_sha', '')[:12]}")
        if feature.get("branch") and entry.get("branch") and feature["branch"] != entry["branch"]:
            fail("CONFLICT", f"{fid} manifest branch {feature['branch']} != registry branch {entry['branch']}")
        if entry.get("valid_until"):
            try:
                if parse_timestamp(entry["valid_until"]) < now:
                    fail("EXPIRED_UAT", f"{fid} {version} approval expired at {entry['valid_until']}")
            except ValueError:
                fail("CONFLICT", f"{fid} {version} has an unparseable valid_until")
        approver = str(entry.get("approver", {}).get("id", "")).lower()
        if approver and approver == str(manifest.get("created_by", "")).lower():
            fail("SEGREGATION", f"{fid}: release creator {manifest['created_by']} cannot be the UAT approver")
        newer = [e for e in history if e.get("version") != version and e.get("status") in (FAILED, REVOKED)
                 and entry.get("timestamp") and e.get("timestamp", "") > entry["timestamp"]]
        if newer:
            result.warn(f"NEWER_FAILURE: {fid} has a newer failed version {newer[-1].get('version')}; "
                        f"releasing approved {version}")
        if not decision["reasons"]:
            decision["decision"] = "APPROVED"
            approved_refs.append(FeatureRef(feature_id=fid, commit_sha=entry["commit_sha"], version=version,
                                            branch=entry.get("branch"), source="uat-registry"))

    # Rejected features from the manifest
    for feature in manifest["rejected_features"]:
        fid = feature["id"]
        decisions.append({"feature": fid, "version": feature.get("version"), "decision": "EXCLUDED",
                          "reasons": ["MANIFEST_REJECTED"], "reason_text": feature.get("reason")})
        history = entries_for(registry, fid)
        if not history:
            result.warn(f"REJECTED_UNKNOWN: rejected feature {fid} has no UAT registry history")
        for entry in history:  # every recorded version of a rejected feature is forbidden
            rejected_refs.append(FeatureRef(feature_id=fid, commit_sha=entry["commit_sha"],
                                                version=entry.get("version"), branch=entry.get("branch"),
                                                source="uat-registry"))
        if feature.get("commit_sha"):
            rejected_refs.append(FeatureRef(feature_id=fid, commit_sha=feature["commit_sha"],
                                            version=feature.get("version"), branch=feature.get("branch"),
                                            source="manifest"))

    # Defense in depth: anything whose latest registry decision is FAILED/REVOKED is
    # forbidden even if the release manager forgot to list it as rejected.
    for fid in sorted({e.get("feature_id") for e in registry.get("entries", [])} - approved_ids - rejected_ids):
        latest = effective_entry(registry, fid)
        if latest and latest.get("status") in (FAILED, REVOKED):
            result.warn(f"AUTO_REJECTED: {fid} latest UAT status {latest['status']} - treated as rejected")
            decisions.append({"feature": fid, "version": latest.get("version"), "decision": "EXCLUDED",
                              "reasons": ["REGISTRY_FAILED"]})
            for entry in entries_for(registry, fid):
                rejected_refs.append(FeatureRef(feature_id=fid, commit_sha=entry["commit_sha"],
                                                version=entry.get("version"), branch=entry.get("branch"),
                                                source="uat-registry"))
    return approved_refs, rejected_refs, decisions


def _add_branch_tips(repo: GitRepo, rejected: list[FeatureRef]) -> list[FeatureRef]:
    """Also forbid the CURRENT tip of each rejected branch (work done after the failed UAT)."""
    extra = []
    seen = {(r.feature_id, r.commit_sha) for r in rejected}
    for ref in list(rejected):
        if not ref.branch:
            continue
        _, sha = repo.resolve_first(ref_candidates(ref.branch))
        if sha and (ref.feature_id, sha) not in seen:
            seen.add((ref.feature_id, sha))
            extra.append(FeatureRef(feature_id=ref.feature_id, commit_sha=sha, version=None,
                                    branch=ref.branch, source="branch-tip"))
    return rejected + extra


def run_release_validation(manifest_path: Path, registry_path: Path, *, verify_git: bool = False,
                           repo_path: Path | str = ".", base_ref: str | None = None,
                           release_ref: str | None = None, integration_refs: list[str] | None = None,
                           expected_release_branch: str | None = None,
                           audit: AuditLogger | None = None) -> dict[str, Any]:
    audit = audit or AuditLogger(None)
    result = ValidationResult()
    report: dict[str, Any] = {"generated_at": iso(utc_now()), "actor": current_actor(), "context": run_context(),
                              "manifest": str(manifest_path), "registry": str(registry_path), "checks": {}}

    manifest_result, manifest = load_and_validate_manifest(Path(manifest_path))
    registry_result, registry = load_and_validate_registry(Path(registry_path))
    report["checks"]["manifest"] = manifest_result.to_dict()
    report["checks"]["registry"] = registry_result.to_dict()
    result.extend(manifest_result, "MANIFEST/")
    result.extend(registry_result, "REGISTRY/")
    release_id = (manifest or {}).get("release_id")
    report["release_id"] = release_id
    audit.log("RELEASE_VALIDATION_STARTED", "INFO", release=release_id,
              details={"verify_git": verify_git, "release_ref": release_ref})

    if manifest is None or registry is None or not result.valid:
        return _conclude(report, result, audit, release_id)

    if manifest.get("uat_registry_sha256"):
        actual = sha256_file(Path(registry_path))
        if actual != manifest["uat_registry_sha256"]:
            result.error(f"INTEGRITY: UAT registry digest {actual[:16]}... does not match manifest pin "
                         f"{manifest['uat_registry_sha256'][:16]}...")
    if expected_release_branch and expected_release_branch != manifest["release_branch"]:
        result.error(f"BRANCH: pull request head '{expected_release_branch}' != manifest release_branch "
                     f"'{manifest['release_branch']}'")

    approved_refs, rejected_refs, decisions = cross_validate(manifest, registry, result)
    report["features"] = decisions
    for d in decisions:
        audit.log("FEATURE_DECISION", d["decision"], release=release_id, feature=d["feature"],
                  version=d.get("version"), approval=d.get("approval"), details={"reasons": d["reasons"]})

    if verify_git:
        repo = GitRepo(repo_path)
        try:
            if not repo.is_repository():
                raise GovernanceError(f"{repo_path} is not a git repository")
            base = base_ref or repo.resolve_first(ref_candidates(manifest["base_branch"]))[0] or manifest["base_branch"]
            release = release_ref or repo.resolve_first(ref_candidates(manifest["release_branch"]))[0] or manifest["release_branch"]
            integrations = integration_refs
            if integrations is None:
                integrations = [repo.resolve_first(ref_candidates(b))[0] or b for b in manifest["integration_branches"]]
            verification = verify_release_contents(
                repo, base_ref=base, release_ref=release, approved=approved_refs,
                rejected=_add_branch_tips(repo, rejected_refs), integration_refs=integrations,
                strict_merges=bool(manifest.get("strict_merges")))
        except GovernanceError as exc:
            result.error(f"GIT: verification could not run: {exc}")
            verification = {"valid": False, "errors": [str(exc)], "warnings": []}
        report["verification"] = verification
        for e in verification.get("errors", []):
            result.error(f"GIT/{e}")
        for w in verification.get("warnings", []):
            result.warn(f"GIT/{w}")
        audit.log("RELEASE_CONTENT_VERIFICATION", "PASSED" if verification.get("valid") else "FAILED",
                  release=release_id, details={"proof": verification.get("proof"),
                                               "sets": verification.get("sets"),
                                               "errors": verification.get("errors", [])})
    return _conclude(report, result, audit, release_id)


def _conclude(report: dict[str, Any], result: ValidationResult, audit: AuditLogger, release_id: str | None) -> dict[str, Any]:
    report["status"] = "APPROVED" if result.valid else "BLOCKED"
    report["errors"] = result.errors
    report["warnings"] = result.warnings
    audit.log("RELEASE_APPROVED" if result.valid else "RELEASE_BLOCKED", report["status"], release=release_id,
              details={"errors": result.errors, "warnings": result.warnings})
    return report


def _summary_markdown(report: dict[str, Any]) -> str:
    icon = "✅" if report["status"] == "APPROVED" else "⛔"
    lines = [f"## {icon} Release {report.get('release_id')} - {report['status']}", "",
             "| Feature | Version | Decision | Reasons |", "|---|---|---|---|"]
    for f in report.get("features", []):
        lines.append(f"| {f['feature']} | {f.get('version') or ''} | {f['decision']} | {', '.join(f['reasons'])} |")
    proof = (report.get("verification") or {}).get("proof")
    if proof:
        lines += ["", f"**Proof:** `{proof['statement']}` holds = **{proof['holds']}**"]
    if report["errors"]:
        lines += ["", "### Errors"] + [f"- {e}" for e in report["errors"]]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--verify-git", action="store_true", help="prove commit-level release content")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base-ref")
    parser.add_argument("--release-ref")
    parser.add_argument("--integration-ref", action="append")
    parser.add_argument("--expected-release-branch")
    parser.add_argument("--audit-file", type=Path)
    parser.add_argument("--audit-required", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    for path in (args.manifest, args.registry):
        if not path.exists():
            annotate("error", f"Required governance file missing: {path}")
            return EXIT_USAGE_OR_INFRA
    try:
        audit = AuditLogger(args.audit_file, required=args.audit_required, source="validate_release")
        report = run_release_validation(
            args.manifest, args.registry, verify_git=args.verify_git, repo_path=args.repo,
            base_ref=args.base_ref, release_ref=args.release_ref, integration_refs=args.integration_ref,
            expected_release_branch=args.expected_release_branch, audit=audit)
    except AuditError as exc:
        annotate("error", f"AUDIT FAILURE - release blocked (fail closed): {exc}")
        return EXIT_AUDIT_FAILURE

    if args.output:
        try:
            write_json(args.output, report)
        except OSError as exc:
            annotate("error", f"cannot write report: {exc}")
            if args.audit_required:
                return EXIT_AUDIT_FAILURE
    for w in report["warnings"]:
        annotate("warning", w)
    for e in report["errors"]:
        annotate("error", e)
    write_step_summary(_summary_markdown(report))
    print(f"Release {report.get('release_id')}: {report['status']} "
          f"({len(report['errors'])} error(s), {len(report['warnings'])} warning(s))")
    if report["status"] == "APPROVED":
        return EXIT_OK
    if any(e.startswith(("MANIFEST/LOAD", "REGISTRY/LOAD", "GIT: ")) for e in report["errors"]):
        return EXIT_USAGE_OR_INFRA
    return EXIT_VALIDATION_FAILED


if __name__ == "__main__":
    sys.exit(main())
