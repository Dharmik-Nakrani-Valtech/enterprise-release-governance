#!/usr/bin/env python3
"""Reverse-merge incidents: a shared branch (test, stage, RS[0-9]*) merged into a feature or release branch.

For every reverse merge the governance layer records an incident:

    when    merged_at (author date), committed_at, detected_at
    who     merged_by (author name/email), committed_by (committer name/email), detected_by (CI actor / hook user)
    branch  the branch that received the merge, and the shared branch it came from
    commit  the merge commit (or squash commit), its shared-branch parent and subject

and the cleanup status of that merge in the history being judged:

    NOT_STARTED             the merge is in the history and was never reverted
    REVERTED                a revert exists and restored the pre-merge files, but the other team's commits are still
                            in the history: the feature must be rebuilt from a clean commit (RB-04)
    REVERTED_WITH_CONFLICT  a revert exists but did NOT restore the pre-merge files (a conflict was resolved by
                            hand, or the revert was edited): content of the shared branch may remain (RB-04)

A cleanup is COMPLETE only when the release no longer contains the merge at all: the feature was rebuilt from
its last clean commit and re-approved. There is no "complete" status inside a contaminated history.

Identity caveat: author/committer come from the commit (set by the developer's git config), not from GitHub
authentication. For pushed commits, GitHub's audit log of the push is the authenticated record.
All functions are read-only.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Sequence

from governance_common import GitRepo, iso, utc_now

NOT_STARTED = "NOT_STARTED"
REVERTED = "REVERTED"
REVERTED_WITH_CONFLICT = "REVERTED_WITH_CONFLICT"
RECOVERY_FOR_STATUS = {NOT_STARTED: "RB-02", REVERTED: "RB-04", REVERTED_WITH_CONFLICT: "RB-04"}

_FMT = "%H%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%cI%x1f%P%x1f%s"
_REVERT_RE = re.compile(r"This reverts commit ([0-9a-f]{40})")


def commit_identity(repo: GitRepo, sha: str) -> dict[str, Any]:
    parts = repo._run(["log", "-1", f"--format={_FMT}", sha]).stdout.rstrip("\n").split("\x1f")
    if len(parts) != 9:
        return {"commit": sha}
    return {"commit": parts[0], "merged_by": {"name": parts[1], "email": parts[2]}, "merged_at": parts[3],
            "committed_by": {"name": parts[4], "email": parts[5]}, "committed_at": parts[6],
            "parents": parts[7].split(), "subject": parts[8]}


def _changed_paths(repo: GitRepo, a: str, b: str) -> set[str]:
    out = repo._run(["diff-tree", "-r", "--name-only", "--no-commit-id", a, b]).stdout
    return {line for line in out.splitlines() if line}


def _blob(repo: GitRepo, rev: str, path: str) -> str | None:
    proc = repo._run(["rev-parse", "--verify", "--quiet", f"{rev}:{path}"], check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def cleanup_status(repo: GitRepo, merge_sha: str, history: Iterable[str]) -> dict[str, Any]:
    """How far the cleanup of `merge_sha` has got, judged over the commits in `history`."""
    reverts = []
    for commit in history:
        message = repo.message(commit)
        if merge_sha in _REVERT_RE.findall(message):
            reverts.append(commit)
    if not reverts:
        return {"status": NOT_STARTED, "reverts": [], "recovery": RECOVERY_FOR_STATUS[NOT_STARTED]}
    parents = repo.parents(merge_sha)
    mainline = parents[0] if parents else merge_sha
    merged_paths = _changed_paths(repo, mainline, merge_sha)
    not_restored, extra = [], []
    for revert in reverts:
        rparents = repo.parents(revert)
        if not rparents:
            continue
        reverted_paths = _changed_paths(repo, rparents[0], revert)
        # A clean revert of `merge_sha` touches only paths the merge brought in, and leaves each of them as it was
        # before the merge - unless later commits changed the same path (that is exactly when revert conflicts).
        extra += sorted(reverted_paths - merged_paths)
        for path in sorted(merged_paths):
            if _blob(repo, revert, path) != _blob(repo, mainline, path):
                not_restored.append(path)
    status = REVERTED_WITH_CONFLICT if (not_restored or extra) else REVERTED
    return {"status": status, "reverts": reverts, "paths_not_restored": sorted(set(not_restored)),
            "paths_changed_beyond_the_merge": sorted(set(extra)), "recovery": RECOVERY_FOR_STATUS[status]}


def build_incident(repo: GitRepo, merge_sha: str, *, branch: str | None, shared_branch: str | None,
                   shared_parent: str | None, history: Iterable[str], detected_by: str, detection: str,
                   kind: str = "merge") -> dict[str, Any]:
    identity = commit_identity(repo, merge_sha)
    return {
        "kind": kind,                                  # merge | squash | message (shared branch no longer present)
        "branch": branch,
        "shared_branch": shared_branch,
        "commit": merge_sha,
        "shared_parent": shared_parent,
        "subject": identity.get("subject"),
        "merged_by": identity.get("merged_by"),
        "merged_at": identity.get("merged_at"),
        "committed_by": identity.get("committed_by"),
        "committed_at": identity.get("committed_at"),
        "detected_at": iso(utc_now()),
        "detected_by": detected_by,
        "detection": detection,                        # pr-validation | release-validation | pre-push | post-merge
        "cleanup": cleanup_status(repo, merge_sha, history),
    }


def summary_lines(incidents: Sequence[dict[str, Any]]) -> list[str]:
    lines = []
    for i in incidents:
        who = (i.get("merged_by") or {}).get("name", "?")
        lines.append(f"{i['commit'][:12]} on {i.get('branch') or '?'} from {i.get('shared_branch') or '?'} "
                     f"by {who} at {i.get('merged_at')} - cleanup {i['cleanup']['status']} "
                     f"(recovery {i['cleanup']['recovery']})")
    return lines
