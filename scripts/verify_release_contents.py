#!/usr/bin/env python3
"""Release Verification Algorithm - proves the git content of a release.

Definitions (all commit sets exclude history already on the base branch B):

    A_f   = commits reachable from the UAT-approved SHA of approved feature f
    FP_x  = first-parent chain of x (the commits "owned" by branch x)
    F     = Forbidden: commits owned by excluded features (rejected, failed, revoked or
            pending UAT - anything not approved for this release)
          = rev-list(rejected tips) - B - approved SHAs
            + commits of FP_rejected that appear inside an approved feature
              without being on that feature's own first-parent chain (contamination)
    T     = Foreign test artifacts:
            merge commits on the first-parent chain of each integration branch (test)
            + direct (non-merge) commits made on test that belong to no known feature
    Allowed = (U A_f) - F - T
    R     = rev-list(release) - B
    G     = governance commits: non-merge commits in R that ONLY change the governance data
            files (release-data/release-manifest.yaml, uat-registry.json, uat-approvers.json);
            validated separately, no product code. Any other file - even under release-data/ - is code.
    M     = assembly merges: merge commits in R - Allowed whose parents are all in
            Allowed, M, G or B

Release is ACCEPTED only when ALL of the following hold:

    1. every approved SHA is an ancestor of the release           (completeness)
    2. R  intersect F = {}                                        (no rejected feature)
    3. R  intersect T = {}                                        (no foreign test artifacts)
    4. A_f intersect (F u T) = {}  for every approved feature     (approved versions are clean)
    5. R - Allowed - M - G = {}                                   (no unknown commits)
    6. patch-id(R) intersect (patch-id(F u T_direct) - patch-id(Allowed)) = {}
                                                                   (no cherry-picked rejected code)
    7. no approved feature contains a merge or squash of a shared branch, recognised by
       commit message - this still works after `test`/`stage` were reset           (TEST_MERGE_IN_APPROVED)
    8. production only: every approved SHA was deployed to Stage (merged into an RS[0-9]* branch
       or stage) - UAT happens on Stage                                            (UNTESTED_APPROVAL)
    9. strict_merges (default): no assembly merge adds content beyond its parents  (MANUAL_MERGE_RESOLUTION)
   10. no release commit is a copy (rebase / cherry-pick, same patch-id) of a commit that a merge into a shared
       branch attributes to a branch outside this release's approved features             (FOREIGN_CHANGE_COPIED)

Known gap: a shared branch imported with an EDITED squash message, or copied by hand, is not
detected (no commit identity or message to recognise). See docs/governance-enhancements.md.
    =>  R == Allowed u M u G  i.e.  Production = Approved - Rejected - Foreign Test Artifacts

Proof certificate: the report carries `certificate`, which lists EVERY commit of R with its class
(APPROVED + features, ASSEMBLY_MERGE, GOVERNANCE, or a violation REJECTED / TEST_ARTIFACT / UNATTRIBUTED).
scripts/verify_release_certificate.py re-checks it independently. Design: docs/release-integrity-verification.md.

Standalone usage (normally invoked through validate_release.py):
    python scripts/verify_release_contents.py --repo . --base-ref origin/main \
        --release-ref origin/RP01122026 \
        --approved PAYMENT=<sha> --approved CUSTOMER=<sha> \
        --rejected REPORTING=<sha> --integration-ref origin/test
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    EXIT_OK, EXIT_USAGE_OR_INFRA, EXIT_VALIDATION_FAILED, GitRepo, GovernanceError,
    ValidationResult, annotate, canonical_json, sha256_text, write_json,
)

MAX_LISTED = 25
DEFAULT_GOVERNANCE_FILES = ("release-data/release-manifest.yaml", "release-data/uat-registry.json",
                            "release-data/uat-approvers.json")


def deployed_commits(repo: GitRepo, base_sha: str, tips: Sequence[str], depth: int = 2) -> set[str]:
    """Commits merged (as non-first parents) into the given deployment branches.

    stage receives RS[0-9]* branch tips; RS[0-9]* branches receive feature commits. Walking two levels
    from stage finds the feature commits even after the RS branch was deleted.
    """
    found: set[str] = set()
    seen: set[str] = set()
    queue = [(t, 0) for t in tips]
    while queue:
        tip, level = queue.pop()
        if tip in seen:
            continue
        seen.add(tip)
        for merge in repo.rev_list([tip], [base_sha], first_parent=True, merges_only=True):
            for parent in repo.parents(merge)[1:]:
                found.add(parent)
                if level + 1 < depth:
                    queue.append((parent, level + 1))
    return found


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


CERTIFICATE_VERSION = 1
PROOF_STATEMENT = "Release == (Approved - Rejected - ForeignTestArtifacts) + AssemblyMerges + GovernanceCommits"
# Classes a release commit may have in an ACCEPTED release; every other class is a violation.
ACCEPTED_CLASSES = ("APPROVED", "ASSEMBLY_MERGE", "GOVERNANCE")
VIOLATION_CLASSES = ("REJECTED", "TEST_ARTIFACT", "UNATTRIBUTED")


def certificate_digest(certificate: dict[str, Any]) -> str:
    """sha256 over the canonical certificate without its own digest field (tamper evidence, not a signature)."""
    return sha256_text(canonical_json({k: v for k, v in certificate.items() if k != "certificate_digest"}))


def build_certificate(*, base_sha: str, release_sha: str, approved: Sequence[FeatureRef],
                      rejected_tips: dict[str, list[str]], integration: dict[str, str],
                      governance_files: Sequence[str], release_commits: set[str],
                      approved_sets: dict[str, set[str]], allowed: set[str], assembly_merges: set[str],
                      governance_commits: set[str], forbidden_by_feature: dict[str, set[str]],
                      test_artifacts: set[str], cherry_picks: Sequence[dict[str, str]],
                      manual_resolutions: dict[str, list[str]], holds: bool) -> dict[str, Any]:
    """Per-commit proof: every commit of the release with the set that justifies it.

    An auditor re-checks it with verify_release_certificate.py, which uses only git and this file."""
    picked = {c["release_commit"]: c["matches_forbidden_commit"] for c in cherry_picks}
    entries = []
    for sha in sorted(release_commits):
        entry: dict[str, Any] = {"sha": sha}
        if sha in allowed:
            entry["class"] = "APPROVED"
            entry["features"] = sorted(f for f, s in approved_sets.items() if sha in s)
        elif sha in assembly_merges:
            entry["class"] = "ASSEMBLY_MERGE"
        elif sha in governance_commits:
            entry["class"] = "GOVERNANCE"
        elif any(sha in s for s in forbidden_by_feature.values()):
            entry["class"] = "REJECTED"
            entry["features"] = sorted(f for f, s in forbidden_by_feature.items() if sha in s)
        elif sha in test_artifacts:
            entry["class"] = "TEST_ARTIFACT"
        else:
            entry["class"] = "UNATTRIBUTED"
        flags = []
        if sha in picked:
            flags.append(f"CHERRY_PICK_OF:{picked[sha]}")
        if sha in manual_resolutions:
            flags.append("MANUAL_MERGE_RESOLUTION")
        if flags:
            entry["flags"] = flags
        entries.append(entry)
    counts: dict[str, int] = {c: 0 for c in (*ACCEPTED_CLASSES, *VIOLATION_CLASSES)}
    for entry in entries:
        counts[entry["class"]] += 1
    certificate = {
        "certificate_version": CERTIFICATE_VERSION,
        "statement": PROOF_STATEMENT,
        "holds": holds,
        "base_sha": base_sha,
        "release_sha": release_sha,
        "approved": [{"feature_id": f.feature_id, "version": f.version, "commit_sha": f.commit_sha} for f in approved],
        "rejected": {fid: sorted(tips) for fid, tips in sorted(rejected_tips.items())},
        "integration": dict(sorted(integration.items())),
        "governance_files": sorted(governance_files),
        "release_digest": _digest(release_commits),
        "counts": counts,
        "entries": entries,
    }
    certificate["certificate_digest"] = certificate_digest(certificate)
    return certificate


# "Merge branch 'feature/x' into test", "Merge remote-tracking branch 'origin/feature/x'", GitHub PR merges.
_SOURCE_BRANCH_RE = re.compile(r"^Merge (?:remote-tracking )?branch '(?:origin/)?([^']+)'"
                               r"|^Merge pull request #\d+ from [^\s/]+/(\S+)")


def shared_branch_contributions(repo: GitRepo, integration_tips: Sequence[str], base_sha: str,
                                integration_names: Sequence[str]) -> dict[str, str]:
    """commit -> the source branch named by the merge that brought it into a shared branch (test, ...).

    Survives rebase and cherry-pick of those commits elsewhere: their patch-ids still identify the owner.
    Merges whose message names no branch, or a shared branch (RS[0-9]* into stage), attribute nothing."""
    owners: dict[str, str] = {}
    for tip in integration_tips:
        for merge in repo.rev_list([tip], [base_sha], first_parent=True, merges_only=True):
            match = _SOURCE_BRANCH_RE.match(repo.subject(merge))
            if not match:
                continue
            branch = match.group(1) or match.group(2)
            if any(fnmatch.fnmatchcase(branch, n) for n in integration_names):
                continue
            parents = repo.parents(merge)
            for commit in repo.rev_list(parents[1:], [parents[0], base_sha], no_merges=True):
                owners.setdefault(commit, branch)
    return owners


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
                            integration_refs: Sequence[str], strict_merges: bool = True,
                            governance_files: Sequence[str] = DEFAULT_GOVERNANCE_FILES,
                            integration_names: Sequence[str] = ("test", "stage", "RS[0-9]*"),
                            uat_refs: Sequence[str] | None = None) -> dict[str, Any]:
    """`uat_refs`: deployment branches where UAT happens (stage, RS[0-9]*). When given (production),
    every approved SHA must have been deployed there."""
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
                             f"owned by excluded feature {fid}")
                report.setdefault("contamination", {})[f"{afid}<-{fid}"] = _describe(repo, list(contaminated))
                own |= contaminated
        forbidden_by_feature[fid] = own
    forbidden = set().union(*forbidden_by_feature.values()) if forbidden_by_feature else set()

    # ---- foreign test artifacts --------------------------------------------
    integration_tips = []
    integration_by_ref: dict[str, str] = {}
    for ref in integration_refs:
        sha = repo.resolve(ref)
        if not sha:
            result.error(f"REF: integration ref '{ref}' cannot be resolved - fail closed (fetch all branches)")
        else:
            integration_tips.append(sha)
            integration_by_ref[ref] = sha
    test_merges, test_direct = collect_test_artifacts(repo, integration_tips, base_sha,
                                                      [*approved_tips, *all_rejected_tips])
    test_artifacts = test_merges | test_direct
    from reverse_merge import build_incident  # local import, same reason as below
    incidents: list[dict[str, Any]] = []

    def shared_branch_of(sha: str) -> str | None:
        for ref, tip in zip(integration_refs, (repo.resolve(r) for r in integration_refs)):
            if tip and repo.is_ancestor(sha, tip):
                return ref.removeprefix("refs/remotes/origin/").removeprefix("origin/").removeprefix("refs/heads/")
        return None

    for feature in approved:
        aset = approved_sets.get(feature.feature_id, set())
        for commit in sorted(aset):
            parents = repo.parents(commit)
            shared_parents = [p for p in parents[1:] if p in test_artifacts]
            if shared_parents:
                incidents.append({"feature": feature.feature_id, "approved_commit": feature.commit_sha,
                                  **build_incident(repo, commit, branch=feature.branch, shared_branch=shared_branch_of(
                                      shared_parents[0]), shared_parent=shared_parents[0], history=aset,
                                      detected_by="release-validation", detection="release-validation")})
    for afid, aset in approved_sets.items():
        tainted = aset & test_artifacts
        if tainted:
            result.error(f"TEST_MERGE_IN_APPROVED: approved {afid} contains {len(tainted)} test artifact(s) "
                         "(test was merged into the feature before approval)")
            report.setdefault("approved_test_contamination", {})[afid] = _describe(repo, list(tainted))

    # Shared-branch merges/squashes inside an approved feature, recognised by message. Catches the
    # accident even after test/stage were reset (their history no longer contains the merge).
    from detect_test_merge import SQUASH_HEADER, _merge_message_re  # local import: avoid a cycle at load
    message_re = _merge_message_re(integration_names)
    for feature in approved:
        if feature.feature_id not in approved_sets:
            continue
        suspicious_msgs = []
        for commit in sorted(approved_sets[feature.feature_id] - test_artifacts):
            parents = repo.parents(commit)
            if len(parents) > 1 and message_re.search(repo.subject(commit)):
                suspicious_msgs.append(commit)
            elif len(parents) == 1 and SQUASH_HEADER in repo.message(commit):
                suspicious_msgs.append(commit)
        if suspicious_msgs:
            result.error(f"TEST_MERGE_IN_APPROVED: approved {feature.feature_id} contains {len(suspicious_msgs)} "
                         "merge/squash commit(s) of a shared branch (test/stage/RS[0-9]*) by commit message")
            report.setdefault("approved_test_contamination", {}).setdefault(feature.feature_id, []).extend(
                _describe(repo, suspicious_msgs))
            known = {i["commit"] for i in incidents}
            for commit in suspicious_msgs:
                if commit not in known:
                    incidents.append({"feature": feature.feature_id, "approved_commit": feature.commit_sha,
                                      **build_incident(repo, commit, branch=feature.branch, shared_branch=None,
                                                       shared_parent=None, history=approved_sets[feature.feature_id],
                                                       detected_by="release-validation", detection="release-validation",
                                                       kind="squash" if len(repo.parents(commit)) == 1 else "message")})
    if incidents:
        report["reverse_merges"] = incidents

    # UAT happens on Stage: an approval is only meaningful for a commit that was deployed there.
    if uat_refs is not None:
        uat_tips = [sha for sha in (repo.resolve(r) for r in uat_refs) if sha]
        deployed = deployed_commits(repo, base_sha, uat_tips)
        for feature in approved:
            if feature.commit_sha not in approved_tips:
                continue
            if feature.commit_sha in deployed:
                continue
            if any(repo.is_ancestor(feature.commit_sha, d) for d in deployed):
                result.warn(f"APPROVED_NOT_DEPLOYED_AS_IS: {feature.feature_id} approved commit "
                            f"{feature.commit_sha[:12]} is older than what was deployed to Stage; confirm UAT covered it")
            else:
                result.error(f"UNTESTED_APPROVAL: {feature.feature_id} approved commit {feature.commit_sha[:12]} was "
                             "never deployed to Stage (not merged into any RS[0-9]* branch or stage)")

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
            result.error(f"REJECTED_CONTENT_INCLUDED: {len(hit)} commit(s) of excluded feature {fid} "
                         "(rejected, failed, revoked or pending UAT) are in the release")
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
            if paths and all(p in governance_files for p in paths):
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
        # A commit made directly on test whose change equals an approved feature's ENTIRE net change is that
        # feature deployed with "Squash and merge" - not foreign code. Only test-direct commits get this
        # exemption; commits of excluded features never do (otherwise cherry-picking them would be hidden).
        approved_net = {repo.net_patch_id(base_sha, f.commit_sha) for f in approved if f.commit_sha in approved_tips}
        approved_net.discard(None)
        test_direct_ids = repo.patch_ids(sorted(test_direct))
        squash_deployments = {sha for sha, pid in test_direct_ids.items() if pid in approved_net}
        suspicious_ids = {pid: sha for sha, pid in repo.patch_ids(sorted(forbidden)).items()}
        suspicious_ids.update({pid: sha for sha, pid in test_direct_ids.items()
                               if sha not in squash_deployments and pid not in suspicious_ids})
        if squash_deployments:
            result.warn(f"SQUASH_DEPLOYMENT: {len(squash_deployments)} commit(s) on a shared branch are squash-merges of "
                        "approved features (allowed; enforce merge commits on test to keep detection precise)")
        candidates = sorted(release_commits - suspicious)
        for sha, pid in repo.patch_ids(candidates).items():
            if pid in suspicious_ids:
                cherry_picks.append({"release_commit": sha, "matches_forbidden_commit": suspicious_ids[pid]})
        if cherry_picks:
            result.error(f"CHERRY_PICKED_FORBIDDEN_CHANGE: {len(cherry_picks)} release commit(s) replicate "
                         "rejected or test-only changes")

    # ---- rule 10: copies of another team's commits that reached a shared branch -------------------
    # A feature that merged `test` and was then REBASED (or had commits cherry-picked) holds new copies of other
    # teams' commits: no merge, no shared-branch message, new SHAs. Their patch-ids still match the originals,
    # whose owner the merge into test names. Only owners outside this release's approved branches are foreign.
    foreign_copies: list[dict[str, str]] = []
    own_branches = {f.branch for f in approved if f.branch}
    owners = shared_branch_contributions(repo, integration_tips, base_sha, integration_names)
    foreign_owned = {c: b for c, b in owners.items() if b not in own_branches and c not in allowed}
    if foreign_owned:
        foreign_ids: dict[str, str] = {}
        for sha, pid in repo.patch_ids(sorted(foreign_owned)).items():
            foreign_ids.setdefault(pid, sha)
        already = {c["release_commit"] for c in cherry_picks}
        for sha, pid in repo.patch_ids(sorted(release_commits - set(foreign_owned) - already)).items():
            if pid in foreign_ids:
                original = foreign_ids[pid]
                foreign_copies.append({"release_commit": sha, "matches_forbidden_commit": original,
                                       "owner_branch": foreign_owned[original]})
        if foreign_copies:
            branches = sorted({c["owner_branch"] for c in foreign_copies})
            result.error(f"FOREIGN_CHANGE_COPIED: {len(foreign_copies)} release commit(s) are copies (rebase or "
                         f"cherry-pick) of commits that {branches} brought into a shared branch, which is not "
                         "approved for this release")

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
            "foreign_copies": foreign_copies,
            "manual_merge_resolutions": manual_resolutions,
        },
        "proof": {
            "statement": PROOF_STATEMENT,
            "holds": equation_holds,
            "release_digest": _digest(release_commits),
            "expected_digest": _digest(expected),
        },
    })
    report["certificate"] = build_certificate(
        base_sha=base_sha, release_sha=release_sha, approved=[a for a in approved if a.commit_sha in approved_tips],
        rejected_tips=rejected_tips, integration=integration_by_ref, governance_files=governance_files,
        release_commits=release_commits, approved_sets=approved_sets, allowed=allowed,
        assembly_merges=assembly_merges, governance_commits=governance_commits,
        forbidden_by_feature=forbidden_by_feature, test_artifacts=test_artifacts,
        cherry_picks=cherry_picks + foreign_copies,
        manual_resolutions=manual_resolutions, holds=equation_holds)
    report["proof"]["certificate_digest"] = report["certificate"]["certificate_digest"]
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
    parser.add_argument("--no-strict-merges", dest="strict_merges", action="store_false",
                        help="only warn about merge commits that add content beyond their parents")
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
