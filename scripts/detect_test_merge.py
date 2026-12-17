#!/usr/bin/env python3
"""Detect merges of shared branches (`test`, `stage`, `RS[0-9]*`) into feature branches, and other
forbidden branch flows.

Branch model (client process):
    main -> <feature>                       development; a feature is any branch that is not
                                            main, test, stage or a release branch
    <feature> -> test                       QA on the shared Test environment
    stage + selected features -> RSDDMMYYYY[_x] -> stage    Stage release (cut from stage), UAT on Stage
    main + UAT-approved features -> RPDDMMYYYY[_x] -> main  Production release (cut from main)

Modes
-----
CI range scan (authoritative, runs in GitHub Actions):
    python scripts/detect_test_merge.py --base <base-sha> --head <head-sha> \
        --head-branch feature/payment [--integration-branch test --integration-branch stage --integration-branch 'RS[0-9]*']

PR branch policy (authoritative):
    python scripts/detect_test_merge.py --check-branches --base-branch feature/payment --head-branch test

Git hook convenience modes (optional, bypassable - never the only control):
    python scripts/detect_test_merge.py --hook pre-push <remote-name> < pushed-refs
    python scripts/detect_test_merge.py --hook post-merge

Detection signals
-----------------
  TEST_MERGE_DETECTED     merge commit whose non-first parent lies on test's first-parent chain
  TEST_ARTIFACTS_PRESENT  range contains test's own merge commits (covers fast-forward / pull of test)
  TEST_ONLY_COMMITS       range contains commits made directly on test (temporary test code)
  TEST_MERGE_MESSAGE      merge subject such as "Merge branch 'test'" (works without test ref)
  TEST_SQUASH_DETECTED    `git merge --squash <shared branch>`: the default squash message lists
                          commits that exist only on a shared branch (an edited message is NOT detected)
  FORBIDDEN_BRANCH_FLOW   PR head/base combination violates branch policy

Exit codes: 0 clean, 1 forbidden flow detected, 2 infrastructure error.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    EXIT_OK, EXIT_USAGE_OR_INFRA, EXIT_VALIDATION_FAILED, FEATURE, PROD_RELEASE, PROD_RELEASE_GLOB, STAGE_RELEASE,
    RELEASE_NAME_FORMAT, STAGE_RELEASE_GLOB, ZERO_SHA, AuditError, AuditLogger, GitRepo, GovernanceError, annotate, branch_kind,
    current_actor, expand_branches, recovery_for, ref_candidates, release_base_branch, release_name_problem,
    write_json,
    write_step_summary,
)
from reverse_merge import build_incident, summary_lines  # noqa: E402

CRITICAL, HIGH, MEDIUM, INFO = "CRITICAL", "HIGH", "MEDIUM", "INFO"
SEVERITY_RANK = {INFO: 0, MEDIUM: 1, HIGH: 2, CRITICAL: 3}

# Branch policy: which kinds of head may be merged into which kind of base (see governance_common.branch_kind).
# A feature is any branch that is not main, test, stage or a release branch, so teams keep their names.
BRANCH_POLICY: dict[str, dict[str, list[str]]] = {
    # Production releases only: RPDDMMYYYY[_SUFFIX] (hotfixes too, e.g. RP14122026_HOTFIX).
    "main":          {"allowed": [PROD_RELEASE], "forbidden": []},
    # Stage releases only: RSDDMMYYYY[_SUFFIX]; UAT runs on stage.
    "stage":         {"allowed": [STAGE_RELEASE], "forbidden": []},
    "test":          {"allowed": [FEATURE], "forbidden": []},
    # A Stage release is cut from stage (bringing stage up to date is allowed) plus selected features.
    STAGE_RELEASE:   {"allowed": [FEATURE, "stage", "main"], "forbidden": ["test", STAGE_RELEASE, PROD_RELEASE]},
    # A Production release is cut from main plus UAT-approved features - never stage, test or an RS branch
    # (an RS branch contains features that may fail UAT).
    PROD_RELEASE:    {"allowed": [FEATURE, "main"], "forbidden": ["test", "stage", STAGE_RELEASE, PROD_RELEASE]},
    FEATURE:         {"allowed": [FEATURE, "main"], "forbidden": ["test", "stage", STAGE_RELEASE, PROD_RELEASE]},
}
PROTECTED_DIRECT_PUSH = ["main", "stage", "test"]
# Branches whose content must never include a shared branch (checked by the hooks): everything but main/test/stage.
GUARDED_KINDS = (FEATURE, STAGE_RELEASE, PROD_RELEASE)
DEFAULT_INTEGRATION = ["test", "stage", STAGE_RELEASE_GLOB]


def integration_for(head_branch: str | None, integration: Sequence[str]) -> list[str]:
    """Shared branches whose content is foreign to `head_branch`. stage is the base of an RS release, not foreign."""
    if head_branch and branch_kind(head_branch) == STAGE_RELEASE:
        return [b for b in integration if b != "stage"]
    return list(integration)


def is_guarded(branch: str) -> bool:
    return bool(branch) and branch_kind(branch) in GUARDED_KINDS


@dataclass
class Finding:
    code: str
    severity: str
    message: str
    commit: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


def _feature_root(branch: str) -> str:
    """feature/payment/api -> feature/payment ; feature_us_2401345 -> feature_us_2401345"""
    parts = branch.split("/")
    return "/".join(parts[:2]) if len(parts) >= 2 else branch


def check_branch_pair(base_branch: str, head_branch: str) -> list[Finding]:
    findings: list[Finding] = []
    base_kind, head_kind = branch_kind(base_branch), branch_kind(head_branch)
    rule = BRANCH_POLICY[base_kind]
    if head_kind in rule["forbidden"]:
        findings.append(Finding("FORBIDDEN_BRANCH_FLOW", CRITICAL,
                                f"Merging '{head_branch}' into '{base_branch}' is forbidden "
                                "(would import unapproved/foreign code)"))
    elif rule["allowed"] and head_kind not in rule["allowed"]:
        hint = f" ({RELEASE_NAME_FORMAT})" if set(rule["allowed"]) & {STAGE_RELEASE, PROD_RELEASE} else ""
        findings.append(Finding("FORBIDDEN_BRANCH_FLOW", CRITICAL,
                                f"'{base_branch}' only accepts {', '.join(rule['allowed'])} branches{hint}; "
                                f"got '{head_branch}'"))
    # A release branch must carry a valid name before it can reach stage or main (branch-name guard).
    for name, kind in ((head_branch, head_kind), (base_branch, base_kind)):
        if kind in (STAGE_RELEASE, PROD_RELEASE) and (problem := release_name_problem(name, kind)):
            findings.append(Finding("INVALID_RELEASE_NAME", CRITICAL, problem))
    if base_kind == FEATURE and head_kind == FEATURE and head_branch != base_branch \
            and not head_branch.startswith(_feature_root(base_branch) + "/") \
            and not base_branch.startswith(head_branch + "/"):
        findings.append(Finding("FOREIGN_FEATURE_FLOW", HIGH,
                                f"Merging another team's feature '{head_branch}' into '{base_branch}' "
                                "couples release decisions; use main as the integration point"))
    return findings


def _name_re(name: str) -> str:
    """Branch name or glob (RS[0-9]*) -> regex fragment."""
    return (re.escape(name).replace(r"\[0\-9\]", "[0-9]")
            .replace(r"\*", "[^'\\s]*").replace(r"\?", "[^'\\s]"))


def _merge_message_re(integration_branches: Sequence[str]) -> re.Pattern[str]:
    names = "|".join(_name_re(b) for b in integration_branches)
    return re.compile(
        rf"^Merge (?:remote-tracking )?branch '(?:origin/)?(?:{names})'"
        rf"|^Merge pull request #\d+ from [^\s/]+/(?:{names})\s*$"
        rf"|^Merge branch '(?:{names})' of ", re.IGNORECASE)


SQUASH_HEADER = "Squashed commit of the following:"
SQUASH_COMMIT_RE = re.compile(r"^commit ([0-9a-f]{40})\b", re.MULTILINE)


def detect_in_range(repo: GitRepo, base: str, head: str, *, integration_branches: Sequence[str] = tuple(DEFAULT_INTEGRATION),
                    head_branch: str | None = None, detection: str = "pr-validation") -> list[Finding]:
    base_sha = repo.resolve(base)
    head_sha = repo.resolve(head)
    if not head_sha:
        raise GovernanceError(f"head '{head}' cannot be resolved")
    if not base_sha:
        raise GovernanceError(f"base '{base}' cannot be resolved")

    commits = set(repo.rev_list([head_sha], [base_sha]))
    merges = repo.rev_list([head_sha], [base_sha], merges_only=True)
    findings: list[Finding] = []
    structural: set[str] = set()

    # Commits OWNED by other feature branches (their first-parent chain) are not "direct test commits".
    # Only the first-parent chain is used: a commit that reached another feature branch through a
    # merge (for example a second branch that also merged test) must not hide temporary test code.
    own_refs = {f"refs/heads/{head_branch}", f"refs/remotes/origin/{head_branch}"} if head_branch else set()
    branch_prefixes = ["refs/remotes/origin/"] if repo.central_refs else ["refs/heads/", "refs/remotes/origin/"]
    other_feature_tips = [sha for name, sha in repo.refs(branch_prefixes).items()
                          if name not in own_refs and not name.endswith("/HEAD")
                          and branch_kind(name.removeprefix("refs/remotes/origin/").removeprefix("refs/heads/")) == FEATURE]
    feature_owned: set[str] = set()
    for tip_sha in set(other_feature_tips):
        feature_owned.update(repo.rev_list([tip_sha], [base_sha], first_parent=True))

    integration_branches = integration_for(head_branch, integration_branches)
    resolved, unavailable = expand_branches(repo, integration_branches, exclude=[head_branch or ""])
    for branch in unavailable:
        findings.append(Finding("INTEGRATION_REF_UNAVAILABLE", MEDIUM,
                                f"'{branch}' not available locally; structural detection limited "
                                "(CI fetches all refs and re-checks)"))
    integration_only: set[str] = set()
    for ref, tip in resolved:
        branch = ref.removeprefix("refs/remotes/origin/").removeprefix("refs/heads/")
        fp_all = set(repo.rev_list([tip], [base_sha], first_parent=True))
        fp_merges = set(repo.rev_list([tip], [base_sha], first_parent=True, merges_only=True))
        direct = set(repo.rev_list([tip], [base_sha], first_parent=True, no_merges=True)) - feature_owned

        for merge in merges:
            for parent in repo.parents(merge)[1:]:
                if parent in fp_all:
                    structural.add(merge)
                    findings.append(Finding("TEST_MERGE_DETECTED", CRITICAL,
                                            f"'{branch}' was merged into {head_branch or head} "
                                            f"(merge {merge[:12]}, parent {parent[:12]} is on {ref})",
                                            commit=merge, details={"integration_ref": ref, "parent": parent,
                                                                   "subject": repo.subject(merge),
                                                                   "shared_branch": branch}))
        hits = commits & fp_merges - structural
        if hits:
            findings.append(Finding("TEST_ARTIFACTS_PRESENT", CRITICAL,
                                    f"{len(hits)} merge commit(s) that exist only on '{branch}' are in the branch "
                                    "(test was pulled/fast-forwarded in)",
                                    details={"commits": sorted(hits)[:25]}))
        direct_hits = commits & direct
        if direct_hits:
            findings.append(Finding("TEST_ONLY_COMMITS", HIGH,
                                    f"{len(direct_hits)} commit(s) made directly on '{branch}' "
                                    "(temporary test code) are in the branch",
                                    details={"commits": sorted(direct_hits)[:25]}))
        # Everything that reached this shared branch but is not part of the head's own work.
        integration_only |= set(repo.rev_list([tip], [base_sha])) - commits

    # `git merge --squash <shared branch>` leaves no merge commit. Its default message lists the squashed
    # commits; any of them that exist only on a shared branch prove the import. An edited message defeats
    # this check - content-level detection is a known gap (docs/governance-enhancements.md).
    for commit in repo.rev_list([head_sha], [base_sha], no_merges=True):
        body = repo.message(commit)
        if SQUASH_HEADER not in body:
            continue
        listed = set(SQUASH_COMMIT_RE.findall(body))
        foreign = sorted(listed & integration_only)
        if foreign:
            structural.add(commit)
            findings.append(Finding("TEST_SQUASH_DETECTED", CRITICAL,
                                    f"commit {commit[:12]} squashes {len(foreign)} commit(s) that exist only on a shared "
                                    "branch (git merge --squash of test/stage/RS[0-9]*)",
                                    commit=commit, details={"squashed_foreign_commits": foreign[:25], "kind": "squash"}))

    pattern = _merge_message_re(integration_branches)
    for merge in merges:
        if merge in structural:
            continue
        subject = repo.subject(merge)
        if pattern.search(subject):
            findings.append(Finding("TEST_MERGE_MESSAGE", HIGH,
                                    f"merge commit {merge[:12]} subject indicates an integration-branch merge: {subject!r}",
                                    commit=merge, details={"kind": "message"}))

    # Scenario 1: record when / who / branch / commit, and how far the cleanup has got, for every reverse merge.
    for f in findings:
        if f.code in ("TEST_MERGE_DETECTED", "TEST_SQUASH_DETECTED", "TEST_MERGE_MESSAGE") and f.commit:
            f.details["incident"] = build_incident(
                repo, f.commit, branch=head_branch or head, shared_branch=f.details.get("shared_branch"),
                shared_parent=f.details.get("parent"), history=commits, detected_by=current_actor(),
                detection=detection, kind=f.details.get("kind", "merge"))
    return findings


def _emit(findings: list[Finding], audit: AuditLogger, context: dict[str, Any], output: Path | None,
          fail_on: str) -> int:
    threshold = SEVERITY_RANK[fail_on]
    blocking = [f for f in findings if SEVERITY_RANK[f.severity] >= threshold]
    for f in findings:
        level = "error" if f in blocking else ("warning" if SEVERITY_RANK[f.severity] >= 1 else "notice")
        annotate(level, f"{f.code}: {f.message}")
        audit.log("TEST_MERGE_DETECTION", "BLOCKED" if f in blocking else "WARNING",
                  feature=context.get("head_branch"), details={**asdict(f), **context})
        if "incident" in f.details:
            audit.log("REVERSE_MERGE_DETECTED", "BLOCKED" if f in blocking else "WARNING",
                      feature=f.details["incident"]["branch"], details=f.details["incident"])
    if not findings:
        audit.log("TEST_MERGE_DETECTION", "CLEAN", feature=context.get("head_branch"), details=context)
    incidents = [f.details["incident"] for f in findings if "incident" in f.details]
    recovery = recovery_for([f"{f.code}: x" for f in blocking])
    payload = {"context": context, "blocking": bool(blocking), "findings": [asdict(f) for f in findings],
               "reverse_merges": incidents, "recovery": recovery}
    if output:
        write_json(output, payload)
    if blocking:
        write_step_summary("## ⛔ Forbidden branch flow detected\n" +
                           "\n".join(f"- **{f.code}** ({f.severity}): {f.message}" for f in blocking) +
                           ("\n\n### Reverse merges\n" + "\n".join(f"- {l}" for l in summary_lines(incidents))
                            if incidents else "") +
                           "\n\n### Recovery\n" + "\n".join(f"- {r['runbook']}: {r['action']}" for r in recovery))
    return EXIT_VALIDATION_FAILED if blocking else EXIT_OK


RECOVERY_TEXT = """
  Recovery (safe, no history rewrite of shared branches):
    NOT pushed yet :  git branch backup/{branch}-$(date +%Y%m%d%H%M%S)   # keeps every commit reachable
                      git log -1 --format='%H %s' <merge-sha>           # the merge listed above: confirm it
                      git reset --keep <merge-sha>^1  # its first parent = your branch before the merge;
                                                      # --keep refuses to discard local work, unlike --hard
                      git cherry-pick <your commits after the merge>    # from the backup branch, if any
    ALREADY pushed :  do NOT force-push. Rebuild the branch from the last approved commit:
                      git switch -c {branch}-clean <last-clean-sha>
                      git cherry-pick <your own commits after that sha>
                      open a PR and request a new UAT run
  The central GitHub release gate will block this branch until it is clean.
"""


def hook_pre_push(repo: GitRepo, remote: str, stdin_lines: Sequence[str], integration: Sequence[str],
                  audit: AuditLogger) -> int:
    all_findings: list[Finding] = []
    for line in stdin_lines:
        parts = line.split()
        if len(parts) != 4:
            continue
        local_ref, local_sha, remote_ref, remote_sha = parts
        if local_sha == ZERO_SHA:
            continue  # branch deletion
        branch = remote_ref.removeprefix("refs/heads/")
        if branch in PROTECTED_DIRECT_PUSH:
            all_findings.append(Finding("DIRECT_PUSH_PROTECTED", CRITICAL,
                                        f"direct push to '{branch}' is not allowed; open a pull request"))
            continue
        if not is_guarded(branch):
            continue
        base = remote_sha if remote_sha != ZERO_SHA and repo.commit_exists(remote_sha) else None
        if base is None:      # a new branch: compare with what it is cut from (stage for RS, main otherwise)
            _, base = repo.resolve_first(ref_candidates(release_base_branch(branch) or "main"))
        if base is None:
            continue
        all_findings.extend(detect_in_range(repo, base, local_sha, integration_branches=integration,
                                            head_branch=branch, detection="pre-push"))
    code = _emit(all_findings, audit, {"mode": "pre-push", "remote": remote}, None, HIGH)
    if code:
        print("\n*** PUSH BLOCKED by release-governance pre-push hook ***" + RECOVERY_TEXT.format(branch="<branch>"),
              file=sys.stderr)
    return code


def hook_post_merge(repo: GitRepo, integration: Sequence[str], audit: AuditLogger) -> int:
    branch = repo.current_branch() or ""
    if not is_guarded(branch):
        return EXIT_OK
    head = repo.resolve("HEAD")
    parents = repo.parents(head) if head else []
    findings: list[Finding] = []
    if len(parents) > 1:
        findings = detect_in_range(repo, parents[0], head, integration_branches=integration, head_branch=branch,
                                   detection="post-merge")
    serious = [f for f in findings if SEVERITY_RANK[f.severity] >= SEVERITY_RANK[HIGH]]
    _emit(findings, audit, {"mode": "post-merge", "head_branch": branch}, None, CRITICAL)
    if serious:
        print("\n" + "!" * 72 + f"\n  WARNING: you merged an integration branch into {branch}.\n"
              "  This branch now contains unapproved code from other features." +
              RECOVERY_TEXT.format(branch=branch) + "!" * 72, file=sys.stderr)
    # post-merge cannot undo the merge. A non-zero code only tells the hook wrapper to record WARNING;
    # the hook itself always exits 0.
    return EXIT_VALIDATION_FAILED if serious else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", help="base commit/ref of the range")
    parser.add_argument("--head", help="head commit/ref of the range")
    parser.add_argument("--base-branch")
    parser.add_argument("--head-branch")
    parser.add_argument("--integration-branch", action="append", dest="integration")
    parser.add_argument("--check-branches", action="store_true")
    parser.add_argument("--hook", choices=["pre-push", "post-merge"])
    parser.add_argument("hook_args", nargs="*")
    parser.add_argument("--fail-on", choices=list(SEVERITY_RANK), default=HIGH)
    parser.add_argument("--audit-file", type=Path)
    parser.add_argument("--audit-required", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    integration = args.integration or list(DEFAULT_INTEGRATION)
    repo = GitRepo(args.repo)

    try:
        if args.hook:
            audit_path = args.audit_file or (repo.git_dir() / "release-governance" / "audit.jsonl")
            audit = AuditLogger(audit_path, required=False, source=f"hook:{args.hook}")
            if args.hook == "pre-push":
                remote = args.hook_args[0] if args.hook_args else "origin"
                return hook_pre_push(repo, remote, sys.stdin.read().splitlines(), integration, audit)
            return hook_post_merge(repo, integration, audit)

        audit = AuditLogger(args.audit_file, required=args.audit_required, source="detect_test_merge")
        findings: list[Finding] = []
        context = {"mode": "ci", "base_branch": args.base_branch, "head_branch": args.head_branch,
                   "base": args.base, "head": args.head}
        if args.check_branches:
            if not (args.base_branch and args.head_branch):
                parser.error("--check-branches requires --base-branch and --head-branch")
            findings += check_branch_pair(args.base_branch, args.head_branch)
        if args.base and args.head:
            if not repo.is_repository():
                raise GovernanceError(f"{args.repo} is not a git repository")
            findings += detect_in_range(repo, args.base, args.head, integration_branches=integration,
                                        head_branch=args.head_branch)
        elif not args.check_branches:
            parser.error("provide --base/--head and/or --check-branches")
        code = _emit(findings, audit, context, args.output, args.fail_on)
        print(json.dumps({"blocking": bool(code), "findings": len(findings)}))
        return code
    except AuditError as exc:
        annotate("error", f"AUDIT FAILURE: {exc}")
        return 3
    except GovernanceError as exc:
        annotate("error", f"detection could not run: {exc}")
        return EXIT_USAGE_OR_INFRA


if __name__ == "__main__":
    sys.exit(main())
