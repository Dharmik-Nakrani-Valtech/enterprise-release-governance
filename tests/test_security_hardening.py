"""Task 9 - Security review: unsafe commands and local metadata tampering.

Proves that (1) the governance tools judge the real object graph even when a clone was tampered with,
(2) tampering is reported, and (3) nothing in the repository tells people or tools to run an unsafe command.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from conftest import GitSandbox, make_manifest, make_registry

from check_clone_state import check_clone_state, mask_url
from governance_common import GitRepo, GovernanceError
from test_client_process import deploy_to_stage
from validate_release import run_release_validation

ROOT = Path(__file__).resolve().parent.parent


def codes(report):
    return {f["code"] for f in report["findings"]}


def levels(report):
    return {f["code"]: f["level"] for f in report["findings"]}


# --------------------------------------------------------------------------- #
# Local metadata tampering: the tools ignore it ...
# --------------------------------------------------------------------------- #
def _hide_the_test_merge(repo, s, how):
    """Rewrite what `git log` shows: the test merge M_bad appears as a plain payment commit."""
    if how == "replace":
        tree = repo.git("rev-parse", f"{s['M_bad']}^{{tree}}")
        fake = repo.git("commit-tree", tree, "-p", s["P2"], "-m", "PAYMENT: harmless")
        repo.git("replace", s["M_bad"], fake)
    elif how == "graft":
        (repo.path / ".git" / "info").mkdir(exist_ok=True)
        (repo.path / ".git" / "info" / "grafts").write_text(f"{s['M_bad']} {s['P2']}\n")


@pytest.mark.parametrize("how", ["replace", "graft"])
def test_history_override_does_not_change_the_verdict(scenario, write_data, how):
    repo, s = scenario
    deploy_to_stage(repo, "RS-2026-11-25", [s["P3"], s["C1"]])          # P3 approved after a real Stage run
    repo.switch("RP-2026-12-03", "main"); repo.merge(s["P3"], "Release: PAYMENT"); repo.merge(s["C1"], "Release: CUSTOMER")
    repo.switch("main")
    data = write_data(make_manifest(release_branch="RP-2026-12-03", release_id="RP-2026-12-03"),
                      make_registry(s, payment_sha=s["P3"]))

    def errors():
        r = run_release_validation(*data, verify_git=True, repo_path=repo.path, base_ref="main",
                                   release_ref="RP-2026-12-03")
        return r["status"], sorted({e.split(":")[0] for e in r["errors"]})

    before = errors()
    _hide_the_test_merge(repo, s, how)
    assert repo.git("log", "--format=%s", "-1", s["M_bad"]) != "Merge branch 'test' into feature/payment" \
        or how == "graft"                                                  # plain git really is fooled
    assert errors() == before and "GIT/TEST_MERGE_IN_APPROVED" in before[1]


def test_redirecting_environment_variables_are_ignored(scenario, tmp_path, monkeypatch):
    repo, s = scenario
    other = GitSandbox(tmp_path / "other").init()
    other.commit("x.txt", "x\n", "unrelated")
    monkeypatch.setenv("GIT_DIR", str(other.path / ".git"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(other.path / ".git" / "objects"))
    monkeypatch.setenv("GIT_REPLACE_REF_BASE", "refs/heads/")
    assert GitRepo(repo.path).resolve("refs/heads/main") == s["c0"]


@pytest.mark.parametrize("command", [["replace", "a", "b"], ["update-ref", "refs/heads/x", "HEAD"],
                                     ["reset", "--hard"], ["clean", "-fd"], ["push", "--force"],
                                     ["config", "core.hooksPath", "/dev/null"], ["config", "--unset", "x"],
                                     ["gc", "--prune=now"], ["reflog", "expire", "--all"]])
def test_git_wrapper_refuses_every_writing_command(scenario, command):
    repo, _ = scenario
    with pytest.raises(GovernanceError):
        GitRepo(repo.path)._run(command)


# --------------------------------------------------------------------------- #
# ... and the clone check reports it
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("how", ["replace", "graft"])
def test_clone_check_reports_history_override(cluster, how):
    _, clones, s = cluster
    rm = clones["release_manager"]
    _hide_the_test_merge(rm, s, how)
    report = check_clone_state(GitRepo(rm.path))
    assert not report["consistent"] and levels(report)["LOCAL_HISTORY_OVERRIDE"] == "ERROR"


def test_clone_check_reports_an_unexpected_origin_without_leaking_credentials(cluster):
    origin, clones, _ = cluster
    fresh = clones["fresh"]
    assert check_clone_state(GitRepo(fresh.path), expected_origin=str(origin))["consistent"]
    fresh.git("remote", "set-url", "origin", "https://dev:s3cr3t-token@evil.example.com/fork.git")
    report = check_clone_state(GitRepo(fresh.path), offline=True, expected_origin=str(origin))
    assert levels(report)["ORIGIN_UNEXPECTED"] == "ERROR"
    assert "s3cr3t" not in repr(report) and report["origin_url"] == "https://***@evil.example.com/fork.git"
    assert mask_url("git@github.example.com:org/repo.git") == "git@github.example.com:org/repo.git"


def test_clone_check_warns_about_borrowed_objects(cluster):
    _, clones, _ = cluster
    fresh = clones["fresh"]
    (fresh.path / ".git" / "objects" / "info" / "alternates").write_text(str(clones["dev_a"].path / ".git/objects"))
    assert levels(check_clone_state(GitRepo(fresh.path)))["ALTERNATE_OBJECTS"] == "WARNING"


# --------------------------------------------------------------------------- #
# No unsafe command is recommended anywhere
# --------------------------------------------------------------------------- #
UNSAFE = {
    "reset --hard": re.compile(r"reset --hard"),
    "clean -f": re.compile(r"clean -[a-z]*f"),
    "force push": re.compile(r"push\s+(?:[^\n]*\s)?(?:--force(?![-\w])|-f\b)"),
    "reset to ORIG_HEAD": re.compile(r"reset --\w+ ORIG_HEAD"),
    "checkout -- (discards edits)": re.compile(r"checkout -- "),
    "branch -D": re.compile(r"branch -D\b"),
}
# Places that NAME the unsafe commands in order to forbid or replace them.
EXPLAINS_UNSAFE = {"docs/security-review.md", "docs/architecture.md"}
EXPLAINS_UNSAFE_LINES = {                                 # lines that name unsafe commands to forbid or replace them
    ("scripts/governance_common.py", "or any other destructive op."),
    ("demo/run_acceptance.py", ") is recommended"),
    ("docs/code-review.md", "| KEEP (already replaced) |"),
    ("docs/code-review.md", "replaced by the exact `<merge-sha>^1`"),
    ("docs/final-proposal.md", "| Unsafe recovery commands ("),
}
SCANNED = ["README.md", "docs", "scripts", ".githooks", ".github", "demo", "deploy", "diagrams"]


def _files():
    for entry in SCANNED:
        path = ROOT / entry
        for f in ([path] if path.is_file() else sorted(path.rglob("*"))):
            if f.is_file() and f.suffix in ("", ".md", ".py", ".sh", ".yml", ".yaml", ".mmd", ".example", ".json"):
                yield f


def test_no_unsafe_command_is_recommended():
    hits = []
    for f in _files():
        rel = f.relative_to(ROOT).as_posix()
        if rel in EXPLAINS_UNSAFE:
            continue
        for number, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            for name, pattern in UNSAFE.items():
                if pattern.search(line) and "unlike --hard" not in line and \
                        not any(rel == r and marker in line for r, marker in EXPLAINS_UNSAFE_LINES):
                    hits.append(f"{rel}:{number}: {name}: {line.strip()[:100]}")
    assert hits == []


def test_every_force_push_advice_uses_a_lease():
    text = (ROOT / "docs/security-review.md").read_text(encoding="utf-8")
    assert "--force-with-lease=<branch>:<expected-sha> --force-if-includes" in text
