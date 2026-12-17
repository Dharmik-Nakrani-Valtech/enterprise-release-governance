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
  8. Features whose latest UAT status is FAILED/REVOKED/PENDING and that are not approved
     in the manifest are EXCLUDED and their commits are forbidden content (AUTO_REJECTED/UAT_PENDING)
  9. Optional --require-registry-pin: the manifest must pin the exact registry revision (INTEGRITY)
 10. Approval metadata in the manifest (uat_entry_id, approved_by, approved_at) must equal the registry's latest
     decision (APPROVAL_MISMATCH); --require-approval-metadata makes it mandatory for production
 10. Optional --approvers: every approval relied on names an allow-listed approver
     authorised for that feature (APPROVER)
 11. Optional --verify-git: commit-level proof via verify_release_contents.py; for production also
     that every approved commit was deployed to Stage (manifest uat_branches, default stage + RS[0-9]*)
 12. Optional --release-actor: manifest created_by must be the person who actually opened the release
     PR, and that person cannot be the UAT approver of any included feature (IDENTITY / SEGREGATION)
 13. Optional --expected-target: stage (RS[0-9]*) or production (RP[0-9]*) (TARGET)

Stage releases (RS[0-9]*, target stage) put SELECTED features on Stage for UAT: each needs a UAT record
that is PENDING or PASSED (FAILED/REVOKED blocks); the record's commit_sha is the commit that is
deployed and tested. Production releases (RP[0-9]*) need PASSED for that exact commit.

Every registry feature appears in the report's decision table as APPROVED, BLOCKED or EXCLUDED
(with the reason), so the release owner sees exactly what enters the release and why.

Usage:
    python scripts/validate_release.py --manifest release-data/release-manifest.yaml \
        --registry release-data/uat-registry.json \
        [--verify-git --repo . --base-ref origin/main --release-ref origin/RP01122026] \
        [--expected-release-branch RP01122026] \
        [--require-registry-pin] [--approvers release-data/uat-approvers.json] \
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
    annotate, current_actor, expand_branches, iso, parse_timestamp, ref_candidates, run_context, sha256_file,
    utc_now, write_json, write_step_summary, recovery_for,
)
from validate_manifest import load_and_validate_manifest  # noqa: E402
from validate_uat_registry import (  # noqa: E402
    FAILED, PASSED, PENDING, REVOKED, approver_problem, effective_entry, entries_for, load_and_validate_registry,
    load_approvers,
)
from reverse_merge import summary_lines  # noqa: E402
from verify_release_contents import FeatureRef, verify_release_contents  # noqa: E402


def _approval_summary(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    if not entry:
        return None
    return {"entry_id": entry.get("entry_id"), "status": entry.get("status"),
            "approver": entry.get("approver", {}).get("id"), "timestamp": entry.get("timestamp"),
            "commit_sha": entry.get("commit_sha")}


def _ts_or_none(value: Any):
    try:
        return parse_timestamp(value)
    except (ValueError, TypeError):
        return None


def cross_validate(manifest: dict[str, Any], registry: dict[str, Any], result: ValidationResult,
                   approvers: dict[str, dict[str, Any]] | None = None, release_actor: str | None = None,
                   require_approval_metadata: bool = False,
                   ) -> tuple[list[FeatureRef], list[FeatureRef], list[dict[str, Any]]]:
    """Validate manifest against registry; return (approved_refs, rejected_refs, decisions).

    `rejected_refs` are the commits that must NOT reach the release: features rejected in the
    manifest, plus every registry feature whose latest decision is FAILED, REVOKED or PENDING.
    """
    now = utc_now()
    approved_refs: list[FeatureRef] = []
    rejected_refs: list[FeatureRef] = []
    decisions: list[dict[str, Any]] = []
    rejected_ids = {f["id"] for f in manifest["rejected_features"]}
    approved_ids = {f["id"] for f in manifest["approved_features"]}
    stage_release = manifest.get("target_environment") == "stage"
    # Stage releases deploy features INTO UAT: PENDING is expected, PASSED is a re-deployment.
    acceptable = (PASSED, PENDING) if stage_release else (PASSED,)
    creators = {str(manifest.get("created_by", "")).lower()}
    if release_actor:
        creators.add(release_actor.lower())
        if release_actor.lower() != str(manifest.get("created_by", "")).lower():
            result.error(f"IDENTITY: manifest created_by '{manifest.get('created_by')}' is not the person who opened "
                         f"the release ({release_actor}); created_by must be the real release creator")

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
        if status not in acceptable:
            hint = " (open a PENDING UAT record before deploying to Stage)" if stage_release else ""
            fail("FAILED_UAT" if status in (FAILED, REVOKED) else "MISSING_UAT",
                 f"{fid} {version} UAT status is {status} (entry {entry.get('entry_id')}){hint}")
        if feature.get("commit_sha") and feature["commit_sha"] != entry.get("commit_sha"):
            fail("CONFLICT", f"{fid} {version} manifest commit {feature['commit_sha'][:12]} != "
                             f"UAT-approved commit {entry.get('commit_sha', '')[:12]}")
        if feature.get("branch") and entry.get("branch") and feature["branch"] != entry["branch"]:
            fail("CONFLICT", f"{fid} manifest branch {feature['branch']} != registry branch {entry['branch']}")
        # Approval metadata recorded in the manifest must be the registry's latest decision, verbatim.
        meta = feature.get("approval")
        if meta and not stage_release:
            mismatches = []
            if meta.get("uat_entry_id") != entry.get("entry_id"):
                mismatches.append(f"uat_entry_id {meta.get('uat_entry_id')} != {entry.get('entry_id')}")
            if str(meta.get("approved_by", "")).lower() != str(entry.get("approver", {}).get("id", "")).lower():
                mismatches.append(f"approved_by {meta.get('approved_by')} != {entry.get('approver', {}).get('id')}")
            if _ts_or_none(meta.get("approved_at")) is None or \
                    _ts_or_none(meta.get("approved_at")) != _ts_or_none(entry.get("timestamp")):
                mismatches.append(f"approved_at {meta.get('approved_at')} != {entry.get('timestamp')}")
            if mismatches:
                fail("APPROVAL_MISMATCH", f"{fid} {version}: manifest approval metadata is not the latest UAT "
                                          f"decision ({'; '.join(mismatches)})")
        elif not stage_release and status == PASSED:
            message = (f"{fid} {version}: manifest has no approval metadata (uat_entry_id, approved_by, approved_at); "
                       f"the registry decision {entry.get('entry_id')} is used")
            if require_approval_metadata:
                fail("APPROVAL_METADATA_MISSING", message)
            else:
                result.warn(f"APPROVAL_METADATA_MISSING: {message}")
        if entry.get("valid_until") and status == PASSED:
            try:
                if parse_timestamp(entry["valid_until"]) < now:
                    fail("EXPIRED_UAT", f"{fid} {version} approval expired at {entry['valid_until']}")
            except ValueError:
                fail("CONFLICT", f"{fid} {version} has an unparseable valid_until")
        approver = str(entry.get("approver", {}).get("id", "")).lower()
        if status == PASSED and approver and approver in creators:
            fail("SEGREGATION", f"{fid}: the release creator cannot be the UAT approver ({approver})")
        if approvers is not None and status == PASSED:
            # Past approvals stay valid when an approver later becomes inactive (require_active=False);
            # they must still be listed and authorised for this feature.
            problem = approver_problem(approvers, entry.get("approver", {}).get("id"), fid, require_active=False)
            if problem:
                fail("APPROVER", f"{fid} {version}: {problem}")
        # Compare parsed timestamps: string comparison breaks across UTC offsets (+02:00 vs Z).
        entry_ts = _ts_or_none(entry.get("timestamp"))
        newer = [e for e in history if e.get("version") != version and e.get("status") in (FAILED, REVOKED)
                 and entry_ts and (_ts_or_none(e.get("timestamp")) or entry_ts) > entry_ts]
        if newer:
            result.warn(f"NEWER_FAILURE: {fid} has a newer failed version {newer[-1].get('version')}; "
                        f"releasing approved {version}")
        if not decision["reasons"]:
            decision["decision"] = "SELECTED_FOR_UAT" if stage_release and status == PENDING else "APPROVED"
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

    # Defense in depth: every registry feature the manifest does not mention is accounted for.
    #   FAILED/REVOKED -> forbidden even if the release manager forgot to list it as rejected.
    #   PENDING        -> forbidden: UAT has not finished, so none of its commits may ship.
    #   PASSED         -> approved but not selected for this release; its commits are not
    #                     allowed content, so including them blocks as UNATTRIBUTED_COMMITS.
    for fid in sorted({e.get("feature_id") for e in registry.get("entries", [])} - approved_ids - rejected_ids):
        latest = effective_entry(registry, fid)
        if not latest:
            continue
        status = latest.get("status")
        if status in (FAILED, REVOKED, PENDING):
            reason = "UAT_PENDING" if status == PENDING else "REGISTRY_FAILED"
            label = "UAT_PENDING" if status == PENDING else "AUTO_REJECTED"
            result.warn(f"{label}: {fid} latest UAT status {status} - excluded, its commits are forbidden")
            decisions.append({"feature": fid, "version": latest.get("version"), "decision": "EXCLUDED",
                              "reasons": [reason]})
            for entry in entries_for(registry, fid):
                rejected_refs.append(FeatureRef(feature_id=fid, commit_sha=entry["commit_sha"],
                                                version=entry.get("version"), branch=entry.get("branch"),
                                                source="uat-registry"))
        else:
            decisions.append({"feature": fid, "version": latest.get("version"), "decision": "EXCLUDED",
                              "reasons": ["NOT_SELECTED"]})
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
                           require_registry_pin: bool = False, skip_registry_pin: bool = False,
                           approvers_path: Path | None = None, release_actor: str | None = None,
                           expected_target: str | None = None, require_approval_metadata: bool = False,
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

    actual_digest = sha256_file(Path(registry_path))
    report["registry_sha256"] = actual_digest
    if skip_registry_pin:
        # Only for re-validating an already gated release against a NEWER registry (pre-deploy check):
        # the pin necessarily differs there; the point is to see the latest decisions.
        result.warn("INTEGRITY: registry pin check skipped (re-validation against a newer registry)")
    elif manifest.get("uat_registry_sha256"):
        if actual_digest != manifest["uat_registry_sha256"]:
            result.error(f"INTEGRITY: UAT registry digest {actual_digest[:16]}... does not match manifest pin "
                         f"{manifest['uat_registry_sha256'][:16]}... (registry changed after the release was "
                         "approved; review the change and re-pin)")
    elif require_registry_pin:
        result.error(f"INTEGRITY: manifest has no uat_registry_sha256 pin; production releases must pin the "
                     f"registry revision they were approved against (current digest {actual_digest})")
    approvers = None
    if approvers_path is not None:
        approvers_result, approvers = load_approvers(Path(approvers_path))
        result.extend(approvers_result, "APPROVERS/")
        if not approvers_result.valid:
            return _conclude(report, result, audit, release_id)
    if expected_target and manifest.get("target_environment") != expected_target:
        result.error(f"TARGET: this release goes to {expected_target} but the manifest targets "
                     f"{manifest.get('target_environment')} (RS[0-9]* -> stage, RP[0-9]* -> production)")
    if expected_release_branch and expected_release_branch != manifest["release_branch"]:
        result.error(f"BRANCH: pull request head '{expected_release_branch}' != manifest release_branch "
                     f"'{manifest['release_branch']}'")

    approved_refs, rejected_refs, decisions = cross_validate(manifest, registry, result, approvers, release_actor,
                                                             require_approval_metadata=require_approval_metadata)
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
            # The base (stage for RS, main for RP) is never foreign: the release is cut from it.
            names = [n for n in (*manifest["integration_branches"], *manifest["integration_branch_patterns"])
                     if n != manifest["base_branch"]]
            # The release branch itself is never foreign to itself (an RS release matches RS[0-9]*).
            own = [manifest["release_branch"]]
            integrations = integration_refs
            if integrations is None:
                found, missing = expand_branches(repo, names, exclude=own)
                # Unresolvable named branches are passed through so the proof fails closed on them.
                integrations = [ref for ref, _ in found] + missing
            uat_refs = None
            if manifest.get("target_environment") == "production":
                found, missing = expand_branches(repo, manifest["uat_branches"], exclude=own)
                if missing:
                    raise GovernanceError(f"UAT branch(es) {missing} cannot be resolved - cannot prove that approved "
                                          "commits were deployed to Stage (fetch all branches)")
                uat_refs = [ref for ref, _ in found]
            verification = verify_release_contents(
                repo, base_ref=base, release_ref=release, approved=approved_refs,
                rejected=_add_branch_tips(repo, rejected_refs), integration_refs=integrations,
                strict_merges=bool(manifest.get("strict_merges", True)), integration_names=names,
                uat_refs=uat_refs)
        except GovernanceError as exc:
            result.error(f"GIT: verification could not run: {exc}")
            verification = {"valid": False, "errors": [str(exc)], "warnings": []}
        report["verification"] = verification
        for e in verification.get("errors", []):
            result.error(f"GIT/{e}")
        for w in verification.get("warnings", []):
            result.warn(f"GIT/{w}")
        for incident in verification.get("reverse_merges", []):
            # Scenario 3/4: the reverse merge is in an approved feature; its cleanup is not complete.
            audit.log("REVERSE_MERGE_DETECTED", "BLOCKED", release=release_id, feature=incident.get("feature"),
                      details=incident)
        report["reverse_merges"] = verification.get("reverse_merges", [])
        audit.log("RELEASE_CONTENT_VERIFICATION", "PASSED" if verification.get("valid") else "FAILED",
                  release=release_id, details={"proof": verification.get("proof"),
                                               "certificate_counts": (verification.get("certificate") or {}).get("counts"),
                                               "sets": verification.get("sets"),
                                               "errors": verification.get("errors", [])})
    return _conclude(report, result, audit, release_id)


def _conclude(report: dict[str, Any], result: ValidationResult, audit: AuditLogger, release_id: str | None) -> dict[str, Any]:
    report["status"] = "APPROVED" if result.valid else "BLOCKED"
    report["errors"] = result.errors
    report["warnings"] = result.warnings
    report["recovery"] = recovery_for(result.errors)
    details: dict[str, Any] = {"errors": result.errors, "warnings": result.warnings, "recovery": report["recovery"]}
    if report.get("reverse_merges"):
        details["reverse_merges"] = [{k: i.get(k) for k in ("feature", "branch", "commit", "merged_by", "merged_at",
                                                            "shared_branch")} | {"cleanup": i["cleanup"]["status"]}
                                     for i in report["reverse_merges"]]
    audit.log("RELEASE_APPROVED" if result.valid else "RELEASE_BLOCKED", report["status"], release=release_id,
              details=details)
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
    if report.get("reverse_merges"):
        lines += ["", "### Reverse merges (cleanup not complete)"] + [f"- {l}" for l in summary_lines(report["reverse_merges"])]
    if report.get("recovery"):
        lines += ["", "### Recovery"] + [f"- **{r['runbook']}** ({r['code']}): {r['action']}" for r in report["recovery"]]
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
    parser.add_argument("--require-approval-metadata", action="store_true",
                        help="production: every approved feature must carry approval metadata matching the registry")
    parser.add_argument("--require-registry-pin", action="store_true",
                        help="block unless the manifest pins uat_registry_sha256 (use for production)")
    parser.add_argument("--skip-registry-pin", action="store_true",
                        help="re-validate against a newer registry than the pinned one (pre-deploy check only)")
    parser.add_argument("--approvers", type=Path,
                        help="approver allow-list; every approval relied on must be authorised")
    parser.add_argument("--release-actor",
                        help="login of the person who opened the release PR (identity + segregation of duties)")
    parser.add_argument("--expected-target", choices=["stage", "production"])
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
            expected_release_branch=args.expected_release_branch,
            require_registry_pin=args.require_registry_pin, skip_registry_pin=args.skip_registry_pin,
            require_approval_metadata=args.require_approval_metadata,
            approvers_path=args.approvers, release_actor=args.release_actor,
            expected_target=args.expected_target, audit=audit)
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
    if any(e.startswith(("MANIFEST/LOAD", "REGISTRY/LOAD", "APPROVERS/LOAD", "GIT: ")) for e in report["errors"]):
        return EXIT_USAGE_OR_INFRA
    return EXIT_VALIDATION_FAILED


if __name__ == "__main__":
    sys.exit(main())
