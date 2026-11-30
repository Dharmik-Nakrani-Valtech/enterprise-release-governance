#!/usr/bin/env python3
"""Release Verification Algorithm - proves the git content of a release.

Definitions (all commit sets exclude history already on the base branch B):

    A_f   = commits reachable from the UAT-approved SHA of approved feature f
    FP_x  = first-parent chain of x (the commits "owned" by branch x)
    F     = Forbidden: commits owned by rejected/failed features
          = rev-list(rejected tips) - B - approved SHAs
            + commits of FP_rejected that appear inside an approved feature
              without being on that feature's own first-parent chain (contamination)
    T     = Foreign test artifacts:
            merge commits on the first-parent chain of each integration branch (test)
            + direct (non-merge) commits made on test that belong to no known feature
    Allowed = (U A_f) - F - T
    R     = rev-list(release) - B
    G     = governance commits: non-merge commits in R that ONLY change release-data/
            (the release manifest); validated separately, no product code
    M     = assembly merges: merge commits in R - Allowed whose parents are all in
            Allowed, M, G or B

Release is ACCEPTED only when ALL of the following hold:

    1. every approved SHA is an ancestor of the release           (completeness)
    2. R  intersect F = {}                                        (no rejected feature)
    3. R  intersect T = {}                                        (no foreign test artifacts)
    4. A_f intersect (F u T) = {}  for every approved feature     (approved versions are clean)
    5. R - Allowed - M - G = {}                                   (no unknown commits)
    6. patch-id(R) intersect patch-id(F u T_direct) = {}           (no cherry-picked rejected code)
    =>  R == Allowed u M u G  i.e.  Production = Approved - Rejected - Foreign Test Artifacts

Standalone usage (normally invoked through validate_release.py):
    python scripts/verify_release_contents.py --repo . --base-ref origin/main \
        --release-ref origin/release/RP-2026-12-01 \
        --approved PAYMENT=<sha> --approved CUSTOMER=<sha> \
        --rejected REPORTING=<sha> --integration-ref origin/test
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    EXIT_OK, EXIT_USAGE_OR_INFRA, EXIT_VALIDATION_FAILED, GitRepo, GovernanceError,
    ValidationResult, annotate, sha256_text, write_json,
)

MAX_LISTED = 25
DEFAULT_GOVERNANCE_PATHS = ("release-data/",)


@dataclass(frozen=True)
class FeatureRef:
    feature_id: str
    commit_sha: str
    version: str | None = None
    branch: str | None = None
    source: str = "registry"


def _describe(repo: GitRepo, shas: Sequence[str], limit: int = MAX_LISTED) -> list[dict[str, str]]:
    ordered = sorted(shas)[:limit]
    info = repo.commit_info(ordered)
    return [{"sha": s, "subject": info.get(s, {}).get("subject", ""), "author": info.get(s, {}).get("author", "")}
            for s in ordered]


def _digest(shas: set[str]) -> str:
    return sha256_text("\n".join(sorted(shas)))


def collect_test_artifacts(repo: GitRepo, integration_tips: Sequence[str], base_sha: str,
                           known_feature_tips: Sequence[str]) -> tuple[set[str], set[str]]:
    """Return (test_merge_commits, test_direct_commits)."""
    merges: set[str] = set()
    direct: set[str] = set()
    for tip in integration_tips:
        merges |= set(repo.rev_list([tip], [base_sha], first_parent=True, merges_only=True))
        direct |= set(repo.rev_list([tip], [base_sha, *known_feature_tips], first_parent=True, no_merges=True))
    return merges, direct


def verify_release_contents(repo: GitRepo, *, base_ref: str, release_ref: str,
                            approved: Sequence[FeatureRef], rejected: Sequence[FeatureRef],
                            integration_refs: Sequence[str], strict_merges: bool = False,
                            governance_paths: Sequence[str] = DEFAULT_GOVERNANCE_PATHS) -> dict[str, Any]:
    result = ValidationResult()
    report: dict[str, Any] = {"base_ref": base_ref, "release_ref": release_ref,
                              "integration_refs": list(integration_refs),
                              "approved": [asdict(a) for a in approved], "rejected": [asdict(r) for r in rejected]}

    if repo.is_shallow():
        result.error("REPOSITORY: shallow clone - full history is required (use fetch-depth: 0)")
    base_sha = repo.resolve(base_ref)
    release_sha = repo.resolve(release_ref)
    if not base_sha:
        result.error(f"REF: base ref '{base_ref}' cannot be resolved")
    if not release_sha:
        result.error(f"REF: release ref '{release_ref}' cannot be resolved")
    report.update(base_sha=base_sha, release_sha=release_sha)
    if not result.valid:
        return _finish(report, result)

    # ---- approved features ------------------------------------------------
    approved_sets: dict[str, set[str]] = {}
    approved_fp: dict[str, set[str]] = {}
    approved_tips: list[str] = []
    for feature in approved:
        if not repo.commit_exists(feature.commit_sha):
            result.error(f"MISSING_COMMIT: approved {feature.feature_id} commit {feature.commit_sha} not in repository")
            continue
        approved_tips.append(feature.commit_sha)
        approved_sets[feature.feature_id] = set(repo.rev_list([feature.commit_sha], [base_sha]))
        approved_fp[feature.feature_id] = set(repo.rev_list([feature.commit_sha], [base_sha], first_parent=True))
    approved_union = set().union(*approved_sets.values()) if approved_sets else set()

    # ---- forbidden (rejected) commits ---------------------------------------
    rejected_tips: dict[str, list[str]] = defaultdict(list)
    for feature in rejected:
        if repo.commit_exists(feature.commit_sha):
            if feature.commit_sha not in rejected_tips[feature.feature_id]:
                rejected_tips[feature.feature_id].append(feature.commit_sha)
        else:
            result.warn(f"REJECTED_UNRESOLVED: {feature.feature_id} commit {feature.commit_sha} not present "
                        "(cannot be in release unless history was rewritten)")
    all_rejected_tips = [s for tips in rejected_tips.values() for s in tips]

    forbidden_by_feature: dict[str, set[str]] = {}
    for fid, tips in rejected_tips.items():
        own = set(repo.rev_list(tips, [base_sha, *approved_tips]))
        fp = set(repo.rev_list(tips, [base_sha], first_parent=True))
        for afid, aset in approved_sets.items():
            contaminated = (aset & fp) - approved_fp[afid]
            if contaminated:
                result.error(f"CONTAMINATED_APPROVAL: approved {afid} contains {len(contaminated)} commit(s) "
                             f"owned by rejected {fid}")
                report.setdefault("contamination", {})[f"{afid}<-{fid}"] = _describe(repo, list(contaminated))
                own |= contaminated
        forbidden_by_feature[fid] = own
    forbidden = set().union(*forbidden_by_feature.values()) if forbidden_by_feature else set()

    # ---- foreign test artifacts --------------------------------------------
    integration_tips = []
    for ref in integration_refs:
        sha = repo.resolve(ref)
        if not sha:
            result.error(f"REF: integration ref '{ref}' cannot be resolved - fail closed (fetch all branches)")
        else:
            integration_tips.append(sha)
    test_merges, test_direct = collect_test_artifacts(repo, integration_tips, base_sha,
                                                      [*approved_tips, *all_rejected_tips])
    test_artifacts = test_merges | test_direct
    for afid, aset in approved_sets.items():
        tainted = aset & test_artifacts
        if tainted:
            result.error(f"TEST_MERGE_IN_APPROVED: approved {afid} contains {len(tainted)} test artifact(s) "
                         "(test was merged into the feature before approval)")
            report.setdefault("approved_test_contamination", {})[afid] = _describe(repo, list(tainted))

    allowed = approved_union - forbidden - test_artifacts

    # ---- release content ----------------------------------------------------
    release_commits = set(repo.rev_list([release_sha], [base_sha]))

    for feature in approved:
        if feature.commit_sha in approved_tips and not repo.is_ancestor(feature.commit_sha, release_sha):
            result.error(f"MISSING_APPROVED_FEATURE: {feature.feature_id} {feature.version or ''} "
                         f"({feature.commit_sha[:12]}) is not contained in the release")

    included_forbidden = {}
    for fid, fset in forbidden_by_feature.items():
        hit = release_commits & fset
        if hit:
            included_forbidden[fid] = _describe(repo, list(hit))
            result.error(f"REJECTED_CONTENT_INCLUDED: {len(hit)} commit(s) of rejected feature {fid} are in the release")
    included_test = release_commits & test_artifacts
    if included_test:
        result.error(f"TEST_ARTIFACTS_INCLUDED: {len(included_test)} foreign test-branch commit(s) are in the release")

    unattributed = release_commits - allowed - forbidden - test_artifacts
    parents_of = {c: repo.parents(c) for c in unattributed}
    merge_candidates = {c for c, ps in parents_of.items() if len(ps) > 1}
    # Governance commits: non-merge commits on the release branch that ONLY touch governance
    # data (e.g. the release manifest). They are validated separately and carry no product code.
    governance_commits: set[str] = set()
    for commit, ps in parents_of.items():
        if len(ps) == 1:
            paths = repo.changed_paths(commit)
            if paths and all(p.startswith(tuple(governance_paths)) for p in paths):
                governance_commits.add(commit)
    assembly_merges: set[str] = set()
    unknown: set[str] = set()
    manual_resolutions: dict[str, list[str]] = {}
    for commit in sorted(unattributed - governance_commits):
        parents = parents_of[commit]
        if len(parents) < 2:
            unknown.add(commit)
            continue
        bad = [p for p in parents
               if p not in allowed and p not in merge_candidates and p not in governance_commits
               and not repo.is_ancestor(p, base_sha)]
        if bad:
            unknown.add(commit)
            continue
        assembly_merges.add(commit)
        paths = repo.merge_conflict_paths(commit)
        if paths:
            manual_resolutions[commit] = paths
    if unknown:
        result.error(f"UNATTRIBUTED_COMMITS: {len(unknown)} commit(s) do not belong to any approved feature "
                     "(unknown feature, post-approval change, or direct commit to the release branch)")
    for commit, paths in manual_resolutions.items():
        message = f"MANUAL_MERGE_RESOLUTION: assembly merge {commit[:12]} changed {len(paths)} path(s) beyond its parents: {paths[:5]}"
        (result.error if strict_merges else result.warn)(message)

    # ---- content fingerprint (cherry-pick detection) ------------------------
    suspicious = forbidden | test_direct
    cherry_picks = []
    if suspicious:
        suspicious_ids = {pid: sha for sha, pid in repo.patch_ids(sorted(suspicious)).items()}
        candidates = sorted(release_commits - suspicious)
        for sha, pid in repo.patch_ids(candidates).items():
            if pid in suspicious_ids:
                cherry_picks.append({"release_commit": sha, "matches_forbidden_commit": suspicious_ids[pid]})
        if cherry_picks:
            result.error(f"CHERRY_PICKED_FORBIDDEN_CHANGE: {len(cherry_picks)} release commit(s) replicate "
                         "rejected or test-only changes")

    # ---- proof ----------------------------------------------------------------
    expected = allowed | assembly_merges | governance_commits
    equation_holds = result.valid and release_commits == expected
    report.update({
        "sets": {
            "approved_commits": len(approved_union),
            "forbidden_commits": len(forbidden),
            "test_artifact_commits": len(test_artifacts),
            "allowed_commits": len(allowed),
            "release_commits": len(release_commits),
            "assembly_merges": len(assembly_merges),
            "governance_commits": len(governance_commits),
        },
        "governance_commits": _describe(repo, list(governance_commits)),
        "findings": {
            "rejected_included": included_forbidden,
            "test_artifacts_included": _describe(repo, list(included_test)),
            "unattributed_commits": _describe(repo, list(unknown)),
            "cherry_picks": cherry_picks,
            "manual_merge_resolutions": manual_resolutions,
        },
        "proof": {
            "statement": "Release == (Approved - Rejected - ForeignTestArtifacts) + AssemblyMerges + GovernanceCommits",
            "holds": equation_holds,
            "release_digest": _digest(release_commits),
            "expected_digest": _digest(expected),
        },
    })
    return _finish(report, result)


def _finish(report: dict[str, Any], result: ValidationResult) -> dict[str, Any]:
    report["valid"] = result.valid
    report["errors"] = result.errors
    report["warnings"] = result.warnings
    return report


def _parse_pairs(values: Sequence[str], source: str) -> list[FeatureRef]:
    refs = []
    for value in values or []:
        fid, _, sha = value.partition("=")
        if not fid or not sha:
            raise SystemExit(f"invalid feature spec '{value}', expected ID=SHA")
        refs.append(FeatureRef(feature_id=fid, commit_sha=sha, source=source))
    return refs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base-ref", required=True)
    parser.add_argument("--release-ref", required=True)
    parser.add_argument("--approved", action="append", default=[], help="FEATURE_ID=SHA (repeatable)")
    parser.add_argument("--rejected", action="append", default=[], help="FEATURE_ID=SHA (repeatable)")
    parser.add_argument("--integration-ref", action="append", default=[])
    parser.add_argument("--strict-merges", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    repo = GitRepo(args.repo)
    if not repo.is_repository():
        annotate("error", f"{args.repo} is not a git repository")
        return EXIT_USAGE_OR_INFRA
    try:
        report = verify_release_contents(
            repo, base_ref=args.base_ref, release_ref=args.release_ref,
            approved=_parse_pairs(args.approved, "cli"), rejected=_parse_pairs(args.rejected, "cli"),
            integration_refs=args.integration_ref, strict_merges=args.strict_merges)
    except GovernanceError as exc:
        annotate("error", f"Verification aborted: {exc}")
        return EXIT_USAGE_OR_INFRA
    if args.output:
        write_json(args.output, report)
    for w in report["warnings"]:
        annotate("warning", w)
    for e in report["errors"]:
        annotate("error", e)
    print(json.dumps({"valid": report["valid"], "proof": report.get("proof")}, indent=2))
    return EXIT_OK if report["valid"] else EXIT_VALIDATION_FAILED


if __name__ == "__main__":
    sys.exit(main())
