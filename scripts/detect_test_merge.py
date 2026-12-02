#!/usr/bin/env python3
"""Detect `test -> feature/*` merges and other forbidden branch flows.

Modes
-----
CI range scan (authoritative, runs in GitHub Actions):
    python scripts/detect_test_merge.py --base <base-sha> --head <head-sha> \
        --head-branch feature/payment [--integration-branch test]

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
  FORBIDDEN_BRANCH_FLOW   PR head/base combination violates branch policy

Exit codes: 0 clean, 1 forbidden flow detected, 2 infrastructure error.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    EXIT_OK, EXIT_USAGE_OR_INFRA, EXIT_VALIDATION_FAILED, ZERO_SHA, AuditError, AuditLogger,
    GitRepo, GovernanceError, annotate, ref_candidates, write_json, write_step_summary,
)

CRITICAL, HIGH, MEDIUM, INFO = "CRITICAL", "HIGH", "MEDIUM", "INFO"
SEVERITY_RANK = {INFO: 0, MEDIUM: 1, HIGH: 2, CRITICAL: 3}

# Branch policy: which heads may be merged into which bases.
# A base pattern maps to (allowed_head_patterns, forbidden_head_patterns).
BRANCH_POLICY: dict[str, dict[str, list[str]]] = {
    # Hotfixes also reach stage/main only through a release/* branch with its own manifest.
    "main":      {"allowed": ["release/*"], "forbidden": []},
    "stage":     {"allowed": ["release/*"], "forbidden": []},
    "test":      {"allowed": ["feature/*", "bugfix/*", "hotfix/*"], "forbidden": []},
    "release/*": {"allowed": ["feature/*", "main"], "forbidden": []},
    "feature/*": {"allowed": [], "forbidden": ["test", "stage", "release/*", "hotfix/*"]},
}
PROTECTED_DIRECT_PUSH = ["main", "stage", "test"]


@dataclass
class Finding:
    code: str
    severity: str
    message: str
    commit: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


def _match(name: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def _feature_root(branch: str) -> str:
    """feature/payment/api -> feature/payment ; feature/payment-hotfix -> feature/payment-hotfix"""
    parts = branch.split("/")
    return "/".join(parts[:2]) if len(parts) >= 2 else branch


def check_branch_pair(base_branch: str, head_branch: str) -> list[Finding]:
    findings: list[Finding] = []
    for base_pattern, rule in BRANCH_POLICY.items():
        if not fnmatch.fnmatchcase(base_branch, base_pattern):
            continue
        if _match(head_branch, rule["forbidden"]):
            findings.append(Finding("FORBIDDEN_BRANCH_FLOW", CRITICAL,
                                    f"Merging '{head_branch}' into '{base_branch}' is forbidden "
                                    "(would import unapproved/foreign code into a feature)"))
        if rule["allowed"] and not _match(head_branch, rule["allowed"]):
            findings.append(Finding("FORBIDDEN_BRANCH_FLOW", CRITICAL,
                                    f"'{base_branch}' only accepts {rule['allowed']}; got '{head_branch}'"))
        if base_pattern == "feature/*" and head_branch.startswith("feature/") \
                and not head_branch.startswith(_feature_root(base_branch) + "/") \
                and not base_branch.startswith(head_branch + "/") \
                and head_branch != base_branch:
            findings.append(Finding("FOREIGN_FEATURE_FLOW", HIGH,
                                    f"Merging another team's feature '{head_branch}' into '{base_branch}' "
                                    "couples release decisions; use main as the integration point"))
        break
    return findings


def _merge_message_re(integration_branches: Sequence[str]) -> re.Pattern[str]:
    names = "|".join(re.escape(b) for b in integration_branches)
    return re.compile(
        rf"^Merge (?:remote-tracking )?branch '(?:origin/)?(?:{names})'"
        rf"|^Merge pull request #\d+ from [^\s/]+/(?:{names})\s*$"
        rf"|^Merge branch '(?:{names})' of ", re.IGNORECASE)


def detect_in_range(repo: GitRepo, base: str, head: str, *, integration_branches: Sequence[str] = ("test",),
                    head_branch: str | None = None) -> list[Finding]:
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
    other_feature_tips = [sha for name, sha in repo.refs(["refs/heads/feature/", "refs/remotes/origin/feature/"]).items()
                          if name not in own_refs]
    feature_owned: set[str] = set()
    for tip_sha in set(other_feature_tips):
        feature_owned.update(repo.rev_list([tip_sha], [base_sha], first_parent=True))

    for branch in integration_branches:
        ref, tip = repo.resolve_first(ref_candidates(branch))
        if not tip:
            findings.append(Finding("INTEGRATION_REF_UNAVAILABLE", MEDIUM,
                                    f"'{branch}' not available locally; structural detection limited "
                                    "(CI fetches all refs and re-checks)"))
            continue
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
                                                                   "subject": repo.subject(merge)}))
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

    pattern = _merge_message_re(integration_branches)
    for merge in merges:
        if merge in structural:
            continue
        subject = repo.subject(merge)
        if pattern.search(subject):
            findings.append(Finding("TEST_MERGE_MESSAGE", HIGH,
                                    f"merge commit {merge[:12]} subject indicates an integration-branch merge: {subject!r}",
                                    commit=merge))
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
    if not findings:
        audit.log("TEST_MERGE_DETECTION", "CLEAN", feature=context.get("head_branch"), details=context)
    payload = {"context": context, "blocking": bool(blocking), "findings": [asdict(f) for f in findings]}
    if output:
        write_json(output, payload)
    if blocking:
        write_step_summary("## ⛔ Forbidden branch flow detected\n" +
                           "\n".join(f"- **{f.code}** ({f.severity}): {f.message}" for f in blocking))
    return EXIT_VALIDATION_FAILED if blocking else EXIT_OK


RECOVERY_TEXT = """
  Recovery (safe, no history rewrite of shared branches):
    NOT pushed yet :  git branch backup/{branch}-$(date +%Y%m%d%H%M%S)
                      git reset --keep ORIG_HEAD      # refuses to discard local work, unlike --hard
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
        if not branch.startswith("feature/"):
            continue
        base = remote_sha if remote_sha != ZERO_SHA and repo.commit_exists(remote_sha) else None
        if base is None:
            _, base = repo.resolve_first(ref_candidates("main"))
        if base is None:
            continue
        all_findings.extend(detect_in_range(repo, base, local_sha, integration_branches=integration,
                                            head_branch=branch))
    code = _emit(all_findings, audit, {"mode": "pre-push", "remote": remote}, None, HIGH)
    if code:
        print("\n*** PUSH BLOCKED by release-governance pre-push hook ***" + RECOVERY_TEXT.format(branch="<branch>"),
              file=sys.stderr)
    return code


def hook_post_merge(repo: GitRepo, integration: Sequence[str], audit: AuditLogger) -> int:
    branch = repo.current_branch() or ""
    if not branch.startswith("feature/"):
        return EXIT_OK
    head = repo.resolve("HEAD")
    parents = repo.parents(head) if head else []
    findings: list[Finding] = []
    if len(parents) > 1:
        findings = detect_in_range(repo, parents[0], head, integration_branches=integration, head_branch=branch)
    serious = [f for f in findings if SEVERITY_RANK[f.severity] >= SEVERITY_RANK[HIGH]]
    _emit(findings, audit, {"mode": "post-merge", "head_branch": branch}, None, CRITICAL)
    if serious:
        print("\n" + "!" * 72 + f"\n  WARNING: you merged an integration branch into {branch}.\n"
              "  This branch now contains unapproved code from other features." +
              RECOVERY_TEXT.format(branch=branch) + "!" * 72, file=sys.stderr)
    return EXIT_OK  # post-merge cannot block; it warns and records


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
    integration = args.integration or ["test"]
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
