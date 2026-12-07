"""Hook Reliability Framework: health check, registration verification, self-test and hook audit records.

Hooks are developer safety controls. These tests prove the framework DETECTS every way the safety net can be
missing or broken; they do not make hooks part of production governance (see test_no_workflow_depends_on_hooks).
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from conftest import GitSandbox

from check_hooks import MANAGED_HOOKS, main as check_hooks_main, run_checks, verify_lock
from governance_common import GitRepo, GovernanceError

ROOT = Path(__file__).resolve().parent.parent
REQUIRED_AUDIT_FIELDS = {"timestamp", "hook", "result", "user", "git_branch"}


def codes(report, severity=None):
    return {f["code"] for f in report["findings"] if severity is None or f["severity"] == severity}


def errors(report):
    return codes(report, "ERROR")


@pytest.fixture
def hooked(tmp_path):
    """Application repository with the governance hooks committed, a local origin, and scripts/ available."""
    repo = GitSandbox(tmp_path / "app").init()
    repo.git("config", "user.name", "Dev O'Brien")
    shutil.copytree(ROOT / ".githooks", repo.path / ".githooks")
    shutil.copytree(ROOT / "scripts", repo.path / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    (repo.path / ".gitignore").write_text("scripts/\n")
    repo.git("add", ".githooks", ".gitignore")
    repo.commit("app.txt", "app\n", "initial")
    origin = tmp_path / "origin.git"
    repo.git("init", "-q", "--bare", "-b", "main", str(origin))
    repo.git("remote", "add", "origin", str(origin))
    repo.git("push", "-q", "--no-verify", "origin", "main")
    repo.git("fetch", "-q", "origin")
    return repo


def install(repo, value=".githooks"):
    repo.git("config", "core.hooksPath", value)


# --------------------------------------------------------------------------- #
# Registration verification
# --------------------------------------------------------------------------- #
def test_correct_installation_is_healthy(hooked):
    install(hooked)
    report = run_checks(hooked.path)
    assert report["healthy"], report["findings"]
    assert report["expected_from"] == "origin/main"
    assert {h["hook"]: h["state"] for h in report["hooks"]} == {"pre-push": "OK", "post-merge": "OK",
                                                                "_hook_audit.sh": "OK"}


def test_missing_installation_is_detected(hooked):
    report = run_checks(hooked.path)
    assert "HOOKS_NOT_INSTALLED" in errors(report)
    assert any("config core.hooksPath .githooks" in (f["remedy"] or "") for f in report["findings"])


@pytest.mark.parametrize("value", ["/dev/null", ""])
def test_disabled_hooks_path_is_detected(hooked, value):
    install(hooked, value)
    assert "HOOKS_DISABLED" in errors(run_checks(hooked.path))


def test_hooks_path_to_missing_directory_is_detected(hooked):
    install(hooked, "githooks-typo")
    assert "INCORRECT_HOOKS_PATH" in errors(run_checks(hooked.path))


def test_hooks_path_to_another_directory_is_detected(hooked, tmp_path):
    other = tmp_path / "team-hooks"
    other.mkdir()
    (other / "pre-push").write_text("#!/bin/sh\nexit 0\n")
    install(hooked, str(other))
    report = run_checks(hooked.path)
    assert "INCORRECT_HOOKS_PATH" in codes(report, "WARNING")
    assert {"HOOK_MODIFIED", "HOOK_MISSING"} <= errors(report)       # foreign pre-push, no post-merge


def test_broken_symlink_hooks_directory_is_detected(hooked, tmp_path):
    link = tmp_path / "hooks-link"
    link.symlink_to(tmp_path / "does-not-exist")
    install(hooked, str(link))
    assert "BROKEN_SYMLINK" in errors(run_checks(hooked.path))


def test_broken_symlink_hook_is_detected(hooked):
    hooks = hooked.path / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "pre-push").symlink_to(hooked.path / ".githooks" / "pre-push-old")     # dangling
    (hooks / "post-merge").symlink_to(hooked.path / ".githooks" / "post-merge")     # valid
    report = run_checks(hooked.path)
    assert "BROKEN_SYMLINK" in errors(report)
    assert "COPY_INSTALL" in codes(report, "WARNING")


def test_renamed_hook_is_reported_disabled(hooked):
    install(hooked)
    (hooked.path / ".githooks" / "pre-push").rename(hooked.path / ".githooks" / "pre-push.disabled")
    assert "HOOK_DISABLED" in errors(run_checks(hooked.path))


# --------------------------------------------------------------------------- #
# Health check
# --------------------------------------------------------------------------- #
def test_non_executable_hook_is_detected(hooked):
    install(hooked)
    os.chmod(hooked.path / ".githooks" / "pre-push", 0o644)
    assert "HOOK_NOT_EXECUTABLE" in errors(run_checks(hooked.path))


def test_locally_modified_hook_fails_the_checksum(hooked):
    install(hooked)
    with (hooked.path / ".githooks" / "pre-push").open("a") as fh:
        fh.write("\n# exit 0 for now\n")
    report = run_checks(hooked.path)
    assert "HOOK_MODIFIED" in errors(report)
    assert any(h["hook"] == "pre-push" and h["sha256"] != h["expected_sha256"] for h in report["hooks"])


@pytest.mark.parametrize("damage", ["crlf", "truncated", "empty"])
def test_corrupted_hook_is_detected(hooked, damage):
    install(hooked)
    path = hooked.path / ".githooks" / "pre-push"
    data = path.read_bytes()
    path.write_bytes({"crlf": data.replace(b"\n", b"\r\n"), "truncated": data[: len(data) // 2], "empty": b""}[damage])
    assert "HOOK_CORRUPTED" in errors(run_checks(hooked.path))


def test_outdated_hook_version_is_detected(hooked):
    install(hooked)
    hooked.switch("feature/old", "main")                       # branch cut before the hooks were updated
    hooked.switch("main")
    hook = hooked.path / ".githooks" / "pre-push"
    hook.write_text(hook.read_text().replace("release-governance-hook-version: 3", "release-governance-hook-version: 4"))
    assert check_hooks_main(["--repo", str(hooked.path), "--write-lock"]) == 0
    hooked.git("add", ".githooks"); hooked.git("commit", "-q", "-m", "hooks v4")
    hooked.git("push", "-q", "--no-verify", "origin", "main")
    hooked.switch("feature/old")
    report = run_checks(hooked.path)
    assert "HOOK_OUTDATED" in errors(report)
    assert {"installed_version": "3", "expected_version": "4"}.items() <= \
        next(h for h in report["hooks"] if h["hook"] == "pre-push").items()


def test_stale_copied_hooks_are_detected(hooked):
    hooks = hooked.path / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    for name in MANAGED_HOOKS:
        shutil.copy2(hooked.path / ".githooks" / name, hooks / name)
    report = run_checks(hooked.path)
    assert report["healthy"] and "COPY_INSTALL" in codes(report, "WARNING")
    copy = hooks / "pre-push"
    copy.write_text(copy.read_text().replace("hook-version: 3", "hook-version: 2"))
    assert "HOOK_OUTDATED" in errors(run_checks(hooked.path))


def test_lock_matches_the_repository_hooks():
    """CI guard: editing a hook without updating .githooks/hooks.lock.json fails the build."""
    assert verify_lock(ROOT / ".githooks") == []


def test_stale_lock_is_detected(hooked):
    with (hooked.path / ".githooks" / "post-merge").open("a") as fh:
        fh.write("\n")
    assert [f.code for f in verify_lock(hooked.path / ".githooks")] == ["LOCK_STALE"]


# --------------------------------------------------------------------------- #
# Self-test: behaviour, not just files
# --------------------------------------------------------------------------- #
def test_self_test_proves_installed_hooks_block(hooked):
    install(hooked)
    report = run_checks(hooked.path, run_self_test=True)
    assert report["self_test"]["passed"], report["self_test"]["log"]
    assert report["healthy"]


def test_self_test_uses_the_python_detector_when_available(hooked, monkeypatch):
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    install(hooked)
    report = run_checks(hooked.path, run_self_test=True)
    assert report["self_test"]["passed"], report["self_test"]["log"]
    assert "info detector mode used: python" in report["self_test"]["log"]


def test_self_test_catches_a_hook_that_no_longer_blocks(hooked):
    install(hooked)
    hook = hooked.path / ".githooks" / "pre-push"
    hook.write_text("#!/usr/bin/env bash\n# release-governance-hook-version: 3\nexit 0\n")   # looks fine, does nothing
    report = run_checks(hooked.path, run_self_test=True)
    assert {"HOOK_MODIFIED", "SELF_TEST_FAILED"} <= errors(report)


def test_self_test_catches_a_non_executable_hook(hooked):
    install(hooked)
    os.chmod(hooked.path / ".githooks" / "pre-push", 0o644)
    report = run_checks(hooked.path, run_self_test=True)
    assert "SELF_TEST_FAILED" in errors(report)
    assert any("not executable" in line for line in report["self_test"]["log"])


# --------------------------------------------------------------------------- #
# Hook audit records
# --------------------------------------------------------------------------- #
def _audit_records(repo):
    path = repo.path / ".git" / "release-governance" / "hook-audit.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_every_hook_execution_writes_an_audit_record(hooked):
    install(hooked)
    hooked.switch("feature/other", "main"); hooked.commit("other.txt", "x\n", "OTHER")
    hooked.switch("test", "main"); hooked.merge("feature/other", "Merge branch 'feature/other' into test")
    hooked.git("push", "-q", "--no-verify", "origin", "test")                   # server-side state, set up without hooks
    hooked.switch("feature/clean", "main"); hooked.commit("clean.txt", "c\n", "CLEAN")
    hooked.git("push", "-q", "origin", "feature/clean")                          # PASSED
    hooked.switch('feature/quote"name', "main"); hooked.commit("q.txt", "q\n", "QUOTE")
    hooked.merge("test", "Merge branch 'test' into feature/quote\"name")          # post-merge WARNING
    with pytest.raises(RuntimeError):
        hooked.git("push", "-q", "origin", 'feature/quote"name')                 # BLOCKED
    hooked.switch("main")
    hooked.merge("feature/clean", "Merge branch 'feature/clean'")                # post-merge on main: SKIPPED

    records = _audit_records(hooked)                    # json.loads succeeded for every line
    assert all(REQUIRED_AUDIT_FIELDS <= r.keys() for r in records)
    assert all(r["timestamp"].endswith("Z") and r["user"] == "Dev O'Brien" for r in records)
    seen = [(r["hook"], r["result"], r["git_branch"]) for r in records]
    assert ("pre-push", "PASSED", "feature/clean") in seen
    assert ("post-merge", "WARNING", 'feature/quote"name') in seen
    assert ("pre-push", "BLOCKED", 'feature/quote"name') in seen
    assert ("post-merge", "SKIPPED", "main") in seen
    blocked = next(r for r in records if r["result"] == "BLOCKED")
    assert blocked["exit_code"] == 1 and blocked["hook_version"] == "3" and blocked["mode"] in ("python", "fallback")


def test_hook_still_works_when_the_audit_log_cannot_be_written(hooked):
    install(hooked)
    blocker = hooked.path / ".git" / "release-governance"
    blocker.write_text("not a directory")                   # mkdir fails
    hooked.switch("feature/clean", "main"); hooked.commit("clean.txt", "c\n", "CLEAN")
    hooked.git("push", "-q", "origin", "feature/clean")    # must not raise: audit failure never changes the outcome


def test_health_check_writes_its_own_audit_record(hooked):
    assert check_hooks_main(["--repo", str(hooked.path), "--quiet"]) == 1        # not installed
    install(hooked)
    assert check_hooks_main(["--repo", str(hooked.path), "--quiet"]) == 0
    results = [(r["hook"], r["result"]) for r in _audit_records(hooked)]
    assert results[-2:] == [("check_hooks", "UNHEALTHY"), ("check_hooks", "HEALTHY")]
    assert "HOOKS_NOT_INSTALLED" in _audit_records(hooked)[-2]["details"]


# --------------------------------------------------------------------------- #
# Hooks stay developer safety controls
# --------------------------------------------------------------------------- #
def test_no_workflow_depends_on_hooks():
    """Authoritative controls run in GitHub Actions; no workflow may use hooks or hook-written data."""
    offending = []
    for wf in (ROOT / ".github" / "workflows").glob("*.yml"):
        text = wf.read_text(encoding="utf-8")
        # The only allowed use: verify the COMMITTED hook files against the committed lock (no hooks installed).
        text = text.replace("python scripts/check_hooks.py --verify-lock --no-audit", "")
        for marker in (".githooks", "hook-audit", "release-governance/audit", "--hook ", "check_hooks.py"):
            if marker in text:
                offending.append(f"{wf.name}: {marker}")
    assert offending == []


def test_git_wrapper_allows_only_reading_config(hooked):
    repo = GitRepo(hooked.path)
    assert repo._run(["config", "--get", "user.name"]).stdout.strip() == "Dev O'Brien"
    for args in (["config", "core.hooksPath", "x"], ["config", "--unset", "core.hooksPath"],
                 ["config", "--get", "--add", "x", "y"], ["config"]):
        with pytest.raises(GovernanceError):
            repo._run(args)
