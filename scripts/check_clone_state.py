#!/usr/bin/env python3
"""Clone State Check - is THIS clone consistent with the central repository?

Developer clone A, developer clone B, the release manager's clone and a fresh CI clone must reach the same
governance verdict. They do when (1) every governance tool reads only central state and (2) the clone's copy of
that central state is current. This script checks (2) and reports anything critical that exists only locally.

    python scripts/check_clone_state.py --repo . [--offline] [--json] [--output clone-state.json]

Findings (ERROR = this clone may reach a different verdict than CI; fix before relying on a local result):

    NO_ORIGIN              ERROR    no `origin` remote: there is no central state to compare with
    CLONE_SHALLOW          ERROR    shallow clone: history-based proofs need full history
    REMOTE_UNREACHABLE     ERROR    `git ls-remote origin` failed (use --offline to skip, freshness then unknown)
    REF_NOT_FETCHED        ERROR    a governed branch exists on the server but not in this clone
    STALE_REF              ERROR    origin/<branch> here differs from the server
    PRUNABLE_REF           ERROR    origin/<branch> here was deleted on the server (git fetch --prune)
    LOCAL_GOVERNANCE_DATA  ERROR    a governance data file in the working tree matches neither origin/main nor the
                                    pushed current branch: uncommitted or unpushed manifest/registry/approver change
    ORIGIN_UNEXPECTED      ERROR    `origin` is not the expected central repository (--expected-origin / env
                                    RELEASE_GOVERNANCE_ORIGIN): every other check would compare with the wrong server
    LOCAL_HISTORY_OVERRIDE ERROR    refs/replace/* or .git/info/grafts rewrite the history a plain `git log` shows (the
                                    governance tools ignore them; people reviewing history would not)
    LOCAL_AUDIT_EVENT      ERROR    a manual governance event (recovery, rebuild ...) exists only in a local file:
                                    record it with the Governance Record workflow
    LOCAL_ONLY_BRANCH      WARNING  a local test/stage/RS[0-9]*/RP[0-9]* branch was never pushed - ignored by every tool
    LOCAL_BRANCH_DIVERGES  WARNING  a local test/stage/RS[0-9]*/RP[0-9]*/main branch differs from origin - ignored
    ALTERNATE_OBJECTS      WARNING  objects/info/alternates borrows objects from another repository
    LOCAL_AUDIT_DRAFT      WARNING  a local draft event (--local-draft) - not evidence until recorded centrally
    FRESHNESS_UNVERIFIED   WARNING  --offline: server not contacted
    LOCAL_HOOK_AUDIT       INFO     developer-safety hook records in .git/ (local by design, never evidence)

`central_state_digest` (sha256 over the governed origin/* refs of this clone) is the same in every clone that is
in sync: compare it across clones, or with `remote_state_digest` (the server's view).
Read-only: only git rev-parse / for-each-ref / ls-remote / config --get are used.
Exit codes: 0 consistent, 1 inconsistent (ERROR findings), 2 usage or infrastructure error.
"""
from __future__ import annotations

import argparse
import fnmatch
import os
import re
import hashlib
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    EXIT_OK, EXIT_USAGE_OR_INFRA, EXIT_VALIDATION_FAILED, GitRepo, GovernanceError, annotate, iso, sha256_text,
    utc_now, write_json,
)

ERROR, WARNING, INFO = "ERROR", "WARNING", "INFO"
# Every branch is governed: a feature is any branch that is not main, test, stage or a release branch.
GOVERNED_BRANCHES = ("*",)
SHARED_LOCAL_BRANCHES = ("main", "test", "stage", "RS[0-9]*", "RP[0-9]*")
GOVERNANCE_DATA = ("release-data/release-manifest.yaml", "release-data/uat-registry.json",
                   "release-data/uat-approvers.json", ".githooks/hooks.lock.json")
MANUAL_SOURCES = ("manual",)
CENTRAL_BRANCH = "main"


@dataclass
class Finding:
    code: str
    level: str
    message: str
    remedy: str = ""


def mask_url(url: str) -> str:
    """Never print credentials embedded in a remote URL (https://user:token@host/...)."""
    return re.sub(r"//[^/@\s]+@", "//***@", url)


def _normalise_url(url: str) -> str:
    url = re.sub(r"//[^/@\s]+@", "//", url.strip()).rstrip("/")
    return url[:-4] if url.endswith(".git") else url


def _governed(branch: str, patterns=GOVERNED_BRANCHES) -> bool:
    return any(fnmatch.fnmatchcase(branch, p) for p in patterns)


def git_blob_sha(content: bytes) -> str:
    """The object id git gives this content (sha1 repositories)."""
    return hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()


def _blob_at(repo: GitRepo, rev: str, path: str) -> str | None:
    proc = repo._run(["rev-parse", "--verify", "--quiet", f"{rev}:{path}"], check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def remote_heads(repo: GitRepo) -> dict[str, str] | None:
    proc = repo._run(["ls-remote", "--heads", "origin"], check=False)
    if proc.returncode != 0:
        return None
    heads = {}
    for line in proc.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if ref.startswith("refs/heads/"):
            heads[ref.removeprefix("refs/heads/")] = sha
    return heads


def _digest(refs: dict[str, str]) -> str:
    return sha256_text("\n".join(f"{b} {s}" for b, s in sorted(refs.items()) if _governed(b)))


def check_clone_state(repo: GitRepo, *, offline: bool = False, expected_origin: str | None = None) -> dict[str, Any]:
    findings: list[Finding] = []
    worktree = Path(repo._run(["rev-parse", "--show-toplevel"]).stdout.strip())
    report: dict[str, Any] = {"report_type": "clone-state", "generated_at": iso(utc_now()), "repo": str(worktree)}

    if not repo.central_refs:
        findings.append(Finding("NO_ORIGIN", ERROR, "no 'origin' remote - nothing central to compare with",
                                "git remote add origin <central repository URL> && git fetch --prune origin"))
    origin_url = repo._run(["config", "--get", "remote.origin.url"], check=False).stdout.strip()
    report["origin_url"] = mask_url(origin_url) if origin_url else None
    expected_origin = expected_origin or os.environ.get("RELEASE_GOVERNANCE_ORIGIN")
    if origin_url and expected_origin and _normalise_url(origin_url) != _normalise_url(expected_origin):
        findings.append(Finding("ORIGIN_UNEXPECTED", ERROR, f"origin is {mask_url(origin_url)}, expected "
                                f"{mask_url(expected_origin)}", "git remote set-url origin <the central repository URL>"))
    git_dir = repo.git_dir()
    replace_refs = repo.refs(["refs/replace/"])
    grafts = git_dir / "info" / "grafts"
    if replace_refs or (grafts.is_file() and grafts.read_text(encoding="utf-8", errors="replace").strip()):
        findings.append(Finding("LOCAL_HISTORY_OVERRIDE", ERROR,
                                f"{len(replace_refs)} replace ref(s)" + (" and .git/info/grafts" if grafts.is_file() else "")
                                + " change what git log shows in this clone (the governance tools ignore them)",
                                "inspect with git replace -l and cat .git/info/grafts; remove after review: "
                                "git replace -d <sha> / move .git/info/grafts aside"))
    if (git_dir / "objects" / "info" / "alternates").is_file():
        findings.append(Finding("ALTERNATE_OBJECTS", WARNING, "objects/info/alternates borrows objects from another "
                                "repository; a commit may exist here only through it",
                                "git repack -a -d, then remove objects/info/alternates (after a backup)"))
    if repo.is_shallow():
        findings.append(Finding("CLONE_SHALLOW", ERROR, "shallow clone - history-based proofs need full history",
                                "git fetch --unshallow origin"))

    tracking = {name.removeprefix("refs/remotes/origin/"): sha
                for name, sha in repo.refs(["refs/remotes/origin/"]).items() if not name.endswith("/HEAD")}
    local = {name.removeprefix("refs/heads/"): sha for name, sha in repo.refs(["refs/heads/"]).items()}
    report["central_state_digest"] = _digest(tracking)

    # ---- freshness: this clone's copy of central refs vs the server ------------------------------
    if repo.central_refs and not offline:
        server = remote_heads(repo)
        if server is None:
            findings.append(Finding("REMOTE_UNREACHABLE", ERROR, "git ls-remote origin failed - freshness unknown",
                                    "check network / credentials, or re-run with --offline"))
        else:
            report["remote_state_digest"] = _digest(server)
            for branch in sorted(b for b in server if _governed(b)):
                if branch not in tracking:
                    findings.append(Finding("REF_NOT_FETCHED", ERROR, f"origin/{branch} exists on the server but not "
                                            "in this clone", "git fetch --prune origin"))
                elif tracking[branch] != server[branch]:
                    findings.append(Finding("STALE_REF", ERROR, f"origin/{branch} is {tracking[branch][:12]} here, "
                                            f"{server[branch][:12]} on the server", "git fetch --prune origin"))
            for branch in sorted(b for b in tracking if _governed(b) and b not in server):
                findings.append(Finding("PRUNABLE_REF", ERROR, f"origin/{branch} was deleted on the server but is "
                                        "still in this clone", "git fetch --prune origin"))
    elif repo.central_refs:
        findings.append(Finding("FRESHNESS_UNVERIFIED", WARNING, "--offline: the server was not contacted"))

    # ---- local branches with shared names: ignored by the tools, reported so nobody relies on them ---
    if repo.central_refs:
        for branch, sha in sorted(local.items()):
            if not _governed(branch, SHARED_LOCAL_BRANCHES):
                continue
            if branch not in tracking:
                findings.append(Finding("LOCAL_ONLY_BRANCH", WARNING, f"local branch {branch} was never pushed; "
                                        "governance tools ignore it (they read origin/" + branch + ")",
                                        f"push it through a PR, or rename it so it cannot be mistaken: git branch -m {branch} wip/{branch}"))
            elif tracking[branch] != sha:
                findings.append(Finding("LOCAL_BRANCH_DIVERGES", WARNING, f"local {branch} ({sha[:12]}) differs from "
                                        f"origin/{branch} ({tracking[branch][:12]}); tools use origin/{branch}",
                                        f"git switch {branch} && git merge --ff-only origin/{branch} (or rename it: git branch -m {branch} wip/{branch})"))

    # ---- governance data that exists only in this working tree ----------------------------------------
    current = repo.current_branch()
    references = [f"refs/remotes/origin/{CENTRAL_BRANCH}"] + ([f"refs/remotes/origin/{current}"] if current else [])
    data = {}
    for rel in GOVERNANCE_DATA:
        path = worktree / rel
        if not path.is_file():
            continue
        local_blob = git_blob_sha(path.read_bytes())
        central = {ref.removeprefix("refs/remotes/"): _blob_at(repo, ref, rel) for ref in references}
        matches = [ref for ref, blob in central.items() if blob == local_blob]
        data[rel] = {"working_tree_blob": local_blob, "matches": matches}
        if repo.central_refs and not matches:
            findings.append(Finding("LOCAL_GOVERNANCE_DATA", ERROR, f"{rel} in this working tree matches neither "
                                    f"{' nor '.join(central)}: a local-only (uncommitted or unpushed) change",
                                    "commit and push it through a pull request, or keep a recoverable copy and restore: "
                                    f"git stash push -m 'local {rel}' -- {rel} && "
                                    f"git restore --source origin/{CENTRAL_BRANCH} -- {rel}"))
    report["governance_data"] = data

    # ---- audit events that exist only in local files --------------------------------------------------
    manual = drafts = 0
    local_files = []
    audit_root = worktree / "audit"
    for path in sorted(audit_root.rglob("*.jsonl")) if audit_root.is_dir() else []:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("source") not in MANUAL_SOURCES:
                continue
            if (event.get("details") or {}).get("local_draft") is True:
                drafts += 1
            else:
                manual += 1
            local_files.append(str(path.relative_to(worktree)))
    if manual:
        findings.append(Finding("LOCAL_AUDIT_EVENT", ERROR, f"{manual} manual governance event(s) exist only in local "
                                f"file(s) {sorted(set(local_files))}",
                                "record each with the Governance Record workflow (docs/multi-repository-support.md), "
                                "then delete the local file"))
    if drafts:
        findings.append(Finding("LOCAL_AUDIT_DRAFT", WARNING, f"{drafts} local draft event(s) - not evidence",
                                "record them with the Governance Record workflow"))
    hook_audit = git_dir / "release-governance"
    if hook_audit.is_dir() and any(hook_audit.glob("*.jsonl")):
        findings.append(Finding("LOCAL_HOOK_AUDIT", INFO, "developer-safety hook records in .git/release-governance/ "
                                "(local by design; CI records the authoritative events)"))

    report["findings"] = [asdict(f) for f in findings]
    report["consistent"] = not any(f.level == ERROR for f in findings)
    report["in_sync_with_server"] = report.get("remote_state_digest") == report["central_state_digest"] \
        if "remote_state_digest" in report else None
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--offline", action="store_true", help="do not contact the server (freshness not verified)")
    parser.add_argument("--expected-origin", help="URL of the central repository (or RELEASE_GOVERNANCE_ORIGIN)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    repo = GitRepo(args.repo)
    if not repo.is_repository():
        annotate("error", f"{args.repo} is not a git repository")
        return EXIT_USAGE_OR_INFRA
    try:
        report = check_clone_state(repo, offline=args.offline, expected_origin=args.expected_origin)
    except (GovernanceError, OSError) as exc:
        annotate("error", f"clone state check could not run: {exc}")
        return EXIT_USAGE_OR_INFRA
    if args.output:
        write_json(args.output, report)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Clone state: {'CONSISTENT' if report['consistent'] else 'INCONSISTENT'}  "
              f"central_state_digest={report['central_state_digest'][:16]}")
        for f in report["findings"]:
            print(f"  {f['level']:<7} {f['code']}: {f['message']}" + (f"\n          fix: {f['remedy']}" if f["remedy"] else ""))
    return EXIT_OK if report["consistent"] else EXIT_VALIDATION_FAILED


if __name__ == "__main__":
    sys.exit(main())
