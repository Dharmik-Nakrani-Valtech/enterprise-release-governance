#!/usr/bin/env python3
"""Feature Record Reconciliation - how developer records reach the release owner.

Two repositories are involved:

    application repository   code, feature/*, test (QA), RS[0-9]* -> stage (UAT)   (developers, release manager)
    governance data          uat-registry.json (+ release manifest)             (UAT leads / release owner)

The release owner runs this against a full clone of the application repository and the registry. It
reconciles what was actually deployed to Stage for UAT (merged into an RS[0-9]* branch or `stage`) with
what was recorded, so gaps are visible BEFORE an RP release is assembled. One verdict per feature:

    READY       latest decision PASSED, record complete, approved commit exists, is clean, is part of
                the feature's history and was deployed to Stage
    RELEASED    the recorded commit is already on main (nothing to decide)
    NOT_READY   anything else, with the reasons

Findings (ERROR blocks selection; WARNING informs):

    MISSING_RECORD          ERROR    feature commits were deployed to Stage but no UAT record exists
    ORPHAN_RECORD           ERROR    recorded commit does not exist in the application repository
    INCOMPLETE_RECORD       ERROR    PASSED record lacks pull_requests, work_items or evidence
    REWRITTEN_HISTORY       ERROR    approved commit is no longer in the feature branch (force-push/rebase)
    CONTAMINATED_APPROVAL   ERROR    approved commit already contains test/stage/RS[0-9]* content
    UNTESTED_APPROVAL       ERROR    approved commit was never deployed to Stage (UAT happens there)
    MANIFEST_NOT_READY      ERROR    the manifest selects a feature version that is NOT_READY
    APPROVED_NOT_DEPLOYED_AS_IS WARNING approved commit is older than what was deployed to Stage
    POST_APPROVAL_CHANGES   WARNING  branch moved on after approval (needs a new UAT for the new commits;
                                     the approved commit itself is still releasable)
    EVIDENCE_UNPINNED       WARNING  evidence has no sha256
    BRANCH_MISSING          WARNING  recorded branch no longer exists (normal after clean-up)
    PENDING / FAILED / REVOKED INFO  UAT not finished or not passed

Usage:
    python scripts/check_feature_records.py --repo ../enterprise-app \\
        --registry release-data/uat-registry.json [--manifest release-data/release-manifest.yaml] \\
        [--base-ref origin/main] [--uat-branch stage --uat-branch 'RS[0-9]*'] \\
        [--integration-branch test --integration-branch stage --integration-branch 'RS[0-9]*'] \\
        [--audit-file audit/out/records.jsonl --audit-required] [--output audit/out/feature-records.json]

Exit codes: 0 no ERROR findings, 1 ERROR findings, 2 data/infrastructure error, 3 audit failure.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    EXIT_AUDIT_FAILURE, EXIT_OK, EXIT_USAGE_OR_INFRA, EXIT_VALIDATION_FAILED, FEATURE, AuditError, AuditLogger,
    GitRepo, branch_kind, GovernanceError, annotate, current_actor, expand_branches, iso, ref_candidates, run_context, utc_now,
    write_json, write_step_summary,
)
from detect_test_merge import CRITICAL, DEFAULT_INTEGRATION, detect_in_range  # noqa: E402
from validate_manifest import load_and_validate_manifest  # noqa: E402
from validate_uat_registry import FAILED, PASSED, REVOKED, effective_entry, load_and_validate_registry  # noqa: E402
from verify_release_contents import deployed_commits  # noqa: E402

ERROR, WARNING, INFO = "ERROR", "WARNING", "INFO"
BRANCH_REF_PREFIXES = ("refs/remotes/origin/", "refs/heads/")
DEFAULT_UAT_BRANCHES = ["stage", "RS[0-9]*"]


@dataclass
class RecordFinding:
    code: str
    level: str
    feature: str | None
    branch: str | None
    message: str
    details: dict[str, Any] = field(default_factory=dict)


def feature_branches(repo: GitRepo) -> dict[str, str]:
    """feature branch name -> tip SHA; the remote-tracking ref wins over a local branch.

    A feature is any branch that is not main, test, stage or a release branch (governance_common.branch_kind).
    """
    tips: dict[str, str] = {}
    prefixes = BRANCH_REF_PREFIXES[:1] if repo.central_refs else BRANCH_REF_PREFIXES   # same in every clone
    refs = repo.refs(list(prefixes))
    for prefix in reversed(prefixes):                   # local first, then overwritten by origin
        for name, sha in refs.items():
            if name.startswith(prefix):
                short = name[len(prefix):]
                if short != "HEAD" and branch_kind(short) == FEATURE:
                    tips[short] = sha
    return tips


def _complete(entry: dict[str, Any]) -> list[str]:
    missing = []
    if not entry.get("pull_requests"):
        missing.append("pull_requests")
    if not entry.get("work_items"):
        missing.append("work_items")
    if entry.get("status") in (PASSED, FAILED, REVOKED) and not entry.get("evidence"):
        missing.append("evidence")
    return missing


def check_feature_records(repo: GitRepo, registry: dict[str, Any], *, base_ref: str,
                          integration_branches: Sequence[str] = tuple(DEFAULT_INTEGRATION),
                          uat_branches: Sequence[str] = tuple(DEFAULT_UAT_BRANCHES),
                          manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    findings: list[RecordFinding] = []

    def add(code, level, feature, branch, message, **details):
        findings.append(RecordFinding(code, level, feature, branch, message, details))

    if repo.is_shallow():
        raise GovernanceError("shallow clone - full history is required (fetch-depth: 0)")
    _, base_sha = repo.resolve_first(ref_candidates(base_ref))
    if not base_sha:
        raise GovernanceError(f"base ref '{base_ref}' cannot be resolved")
    uat_found, uat_missing = expand_branches(repo, uat_branches)
    if uat_missing:
        raise GovernanceError(f"UAT branch(es) {uat_missing} cannot be resolved - fetch all branches")
    # Deployed to Stage = merged into stage / RS[0-9]*. Features already released still count as deployed.
    deployed = deployed_commits(repo, base_sha, [sha for _, sha in uat_found])

    tips = feature_branches(repo)
    entries = [e for e in registry.get("entries", []) if isinstance(e, dict)]
    recorded_branches = {e.get("branch") for e in entries}

    def owned(branch: str) -> set[str]:
        return set(repo.rev_list([tips[branch]], [base_sha], first_parent=True)) if branch in tips else set()

    # 1. Developer side -> records: every feature commit deployed to Stage must be covered by a record.
    #    A branch cut from a recorded branch shares its deployed commits; only commits that NO recorded
    #    branch owns are unrecorded work.
    recorded_owned: set[str] = set()
    for branch in recorded_branches:
        recorded_owned |= owned(branch)
    unrecorded: dict[str, list[str]] = {}
    for branch in sorted(tips):
        if branch in recorded_branches:
            continue
        unexplained = sorted((owned(branch) & deployed) - recorded_owned)
        if unexplained:
            unrecorded[branch] = unexplained
            add("MISSING_RECORD", ERROR, None, branch,
                f"{branch} was deployed to Stage (at {unexplained[0][:12]}) but has no UAT record; it cannot be "
                "selected for a Production release until the UAT lead records a decision",
                deployed_commits=unexplained)

    def evaluate(entry: dict[str, Any]) -> dict[str, Any]:
        """Readiness of one recorded feature version; records findings."""
        fid, branch, sha, status = entry.get("feature_id"), entry.get("branch"), entry.get("commit_sha"), entry.get("status")
        row = {"feature": fid, "version": entry.get("version"), "branch": branch, "status": status,
               "approved_commit": sha if status == PASSED else None, "entry_id": entry.get("entry_id"),
               "reasons": []}

        def flag(code, level, message, **details):
            add(code, level, fid, branch, message, **details)
            if level == ERROR:
                row["reasons"].append(code)

        if not repo.commit_exists(sha):
            flag("ORPHAN_RECORD", ERROR, f"{fid} {entry.get('version')}: recorded commit {sha[:12]} does not exist in "
                                         "the application repository (wrong repository, typo or rewritten history)")
            row["readiness"] = "NOT_READY"
            return row
        if repo.is_ancestor(sha, base_sha):
            row["readiness"] = "RELEASED"
            return row
        tip = tips.get(branch)
        if tip is None:
            add("BRANCH_MISSING", WARNING, fid, branch, f"{fid}: branch {branch} not found in the application repository")
        missing = _complete(entry)
        if missing:
            flag("INCOMPLETE_RECORD", ERROR if status == PASSED else WARNING,
                 f"{fid} {entry.get('version')} ({status}) record lacks {missing}", missing=missing)
        unpinned = [ev.get("uri") for ev in entry.get("evidence", []) if not ev.get("sha256")]
        if unpinned:
            add("EVIDENCE_UNPINNED", WARNING, fid, branch, f"{fid}: {len(unpinned)} evidence item(s) without sha256",
                uris=unpinned)
        if status != PASSED:
            add(status, INFO, fid, branch, f"{fid} {entry.get('version')}: latest UAT decision is {status}")
            row["reasons"].append("UAT_" + status)
            row["readiness"] = "NOT_READY"
            return row
        if tip is not None:
            if not repo.is_ancestor(sha, tip):
                flag("REWRITTEN_HISTORY", ERROR, f"{fid}: approved commit {sha[:12]} is no longer part of {branch} "
                                                 "(branch was force-pushed or rebased after approval)")
            elif tip != sha:
                ahead = repo.rev_list([tip], [sha])
                add("POST_APPROVAL_CHANGES", WARNING, fid, branch,
                    f"{fid}: {branch} has {len(ahead)} commit(s) after the approved commit {sha[:12]}; they need a new "
                    "UAT. The approved commit itself is still releasable.", commits=ahead[:25])
        if sha not in deployed:
            if any(repo.is_ancestor(sha, d) for d in deployed):
                add("APPROVED_NOT_DEPLOYED_AS_IS", WARNING, fid, branch,
                    f"{fid}: approved commit {sha[:12]} is older than what was deployed to Stage; confirm UAT covered it")
            else:
                flag("UNTESTED_APPROVAL", ERROR, f"{fid}: approved commit {sha[:12]} was never deployed to Stage "
                                                 "(not merged into any RS[0-9]* branch or stage)")
        contamination = [f for f in detect_in_range(repo, base_sha, sha, integration_branches=integration_branches,
                                                     head_branch=branch) if f.severity == CRITICAL]
        if contamination:
            flag("CONTAMINATED_APPROVAL", ERROR, f"{fid}: approved commit {sha[:12]} already contains shared-branch "
                                                 f"content ({', '.join(sorted({f.code for f in contamination}))})")
        row["readiness"] = "NOT_READY" if row["reasons"] else "READY"
        return row

    # 2. Records -> repository: latest decision per feature.
    features = [evaluate(effective_entry(registry, fid)) for fid in sorted({e.get("feature_id") for e in entries})]

    # 3. Manifest -> readiness of the EXACT version it selects (a newer PENDING version does not matter).
    if manifest is not None:
        production = manifest.get("target_environment") == "production"
        for feature in manifest.get("approved_features", []):
            fid, version = feature["id"], feature.get("version")
            entry = effective_entry(registry, fid, version) if version else effective_entry(registry, fid)
            if entry is None:
                add("MANIFEST_NOT_READY", ERROR, fid, feature.get("branch"),
                    f"manifest selects {fid} {version or ''} but there is no UAT record for it")
                continue
            if not production:              # Stage release: deploying for UAT, a PENDING record is enough
                continue
            row = next((r for r in features if r["entry_id"] == entry.get("entry_id")), None) or evaluate(entry)
            if row.get("readiness") not in ("READY", "RELEASED"):
                add("MANIFEST_NOT_READY", ERROR, fid, row.get("branch"),
                    f"manifest approves {fid} {entry.get('version')} but it is NOT_READY ({', '.join(row['reasons'])})")

    errors = [f for f in findings if f.level == ERROR]
    return {
        "report_type": "feature-record-reconciliation",
        "generated_at": iso(utc_now()), "generated_by": current_actor(), "context": run_context(),
        "base_sha": base_sha, "uat_branches": [ref for ref, _ in uat_found],
        "features": features,
        "unrecorded_stage_branches": sorted(unrecorded),
        "findings": [asdict(f) for f in findings],
        "valid": not errors,
        "errors": [f"{f.code}: {f.message}" for f in errors],
        "warnings": [f"{f.code}: {f.message}" for f in findings if f.level == WARNING],
    }


def _summary_markdown(report: dict[str, Any]) -> str:
    lines = ["## Feature record reconciliation", "", "| Feature | Branch | Latest UAT | Readiness | Reasons |",
             "|---|---|---|---|---|"]
    for f in report["features"]:
        lines.append(f"| {f['feature']} {f.get('version') or ''} | {f.get('branch')} | {f.get('status')} | "
                     f"{f.get('readiness')} | {', '.join(f['reasons'])} |")
    for b in report["unrecorded_stage_branches"]:
        lines.append(f"| - | {b} | none | NOT_READY | MISSING_RECORD |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=".", help="full clone of the APPLICATION repository")
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--base-ref", default="main")
    parser.add_argument("--uat-branch", action="append", dest="uat", help="where UAT happens (default: stage, RS[0-9]*)")
    parser.add_argument("--integration-branch", action="append", dest="integration")
    parser.add_argument("--audit-file", type=Path)
    parser.add_argument("--audit-required", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    registry_result, registry = load_and_validate_registry(args.registry)
    manifest = None
    if args.manifest:
        manifest_result, manifest = load_and_validate_manifest(args.manifest)
        registry_result.extend(manifest_result, "MANIFEST/")
    if registry is None or not registry_result.valid:
        for e in registry_result.errors:
            annotate("error", e)
        return EXIT_USAGE_OR_INFRA
    repo = GitRepo(args.repo)
    try:
        if not repo.is_repository():
            raise GovernanceError(f"{args.repo} is not a git repository")
        report = check_feature_records(repo, registry, base_ref=args.base_ref,
                                       integration_branches=args.integration or list(DEFAULT_INTEGRATION),
                                       uat_branches=args.uat or (manifest or {}).get("uat_branches") or DEFAULT_UAT_BRANCHES,
                                       manifest=manifest)
    except GovernanceError as exc:
        annotate("error", f"reconciliation could not run: {exc}")
        return EXIT_USAGE_OR_INFRA
    try:
        audit = AuditLogger(args.audit_file, required=args.audit_required, source="check_feature_records")
        for f in report["features"]:
            audit.log("FEATURE_RECORD_CHECK", f.get("readiness", "NOT_READY"), feature=f["feature"],
                      version=f.get("version"), details={"reasons": f["reasons"], "branch": f.get("branch")})
        for b in report["unrecorded_stage_branches"]:
            audit.log("FEATURE_RECORD_CHECK", "MISSING_RECORD", details={"branch": b})
    except AuditError as exc:
        annotate("error", f"AUDIT FAILURE: {exc}")
        return EXIT_AUDIT_FAILURE

    if args.output:
        write_json(args.output, report)
    for w in report["warnings"]:
        annotate("warning", w)
    for e in report["errors"]:
        annotate("error", e)
    write_step_summary(_summary_markdown(report))
    print(_summary_markdown(report))
    print(json.dumps({"valid": report["valid"], "errors": len(report["errors"]),
                      "warnings": len(report["warnings"])}))
    return EXIT_OK if report["valid"] else EXIT_VALIDATION_FAILED


if __name__ == "__main__":
    sys.exit(main())
