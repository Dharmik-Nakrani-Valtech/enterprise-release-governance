"""Task 8 - Failure mode analysis: the failure modes that had no dedicated test before.

Force push and rebase (and missing governance data at the CLI) are proven here. The other modes are proven in
their task files; docs/failure-analysis.md maps every mode to its tests.
"""
from __future__ import annotations

import subprocess
import sys

import pytest

from conftest import RELEASE_ID, SCRIPTS, STAGE_RELEASE_ID, GitSandbox, make_manifest, make_registry

from test_client_process import assemble, codes, deploy_to_stage, validate
from test_governance_hardening import _registry, entry


def two_feature_repo(tmp_path):
    """payment and customer (approved), search (another team, never approved); payment + search QA'd on test."""
    r = GitSandbox(tmp_path / "fm").init()
    s = {"c0": r.commit("README.md", "app\n", "initial")}
    r.switch("feature/payment", "main"); s["P1"] = r.commit("payment.py", "v1\n", "PAYMENT 1")
    r.switch("feature/customer", "main"); s["C1"] = r.commit("customer.py", "v1\n", "CUSTOMER 1")
    r.switch("feature/search", "main"); s["S1"] = r.commit("search.py", "v1\n", "SEARCH 1")
    r.switch("test", "main")
    r.merge(s["P1"], "Merge branch 'feature/payment' into test")
    r.merge(s["S1"], "Merge branch 'feature/search' into test")
    r.switch("main")
    return r, s


def release_with(r, s, pay, write_data):
    deploy_to_stage(r, "RS20112026", [pay, s["C1"]])
    assemble(r, RELEASE_ID, [pay, s["C1"]])
    return write_data(make_manifest(rejected=[]), _registry(
        entry("UAT-0001", "PAYMENT", "2.3.0", "feature/payment", pay, "PASSED", "2026-11-20T10:00:00Z"),
        entry("UAT-0002", "CUSTOMER", "1.8.0", "feature/customer", s["C1"], "PASSED", "2026-11-20T11:00:00Z",
              approver="uat.lead.b")))


# --------------------------------------------------------------------------- #
# Rebase
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("delete_other_branch", [False, True])
def test_rebase_that_copies_another_teams_commits_is_blocked(tmp_path, write_data, delete_other_branch):
    r, s = two_feature_repo(tmp_path)
    r.switch("feature/payment"); r.merge("test", "Merge branch 'test' into feature/payment")
    r.git("rebase", "-q", "main")                                   # flattens test: SEARCH 1 becomes a new commit
    pay = r.head(); r.switch("main")
    if delete_other_branch:
        r.git("branch", "-D", "feature/search")                     # the test merge still names its owner
    report = validate(r, *release_with(r, s, pay, write_data), RELEASE_ID)
    assert report["status"] == "BLOCKED" and "FOREIGN_CHANGE_COPIED" in codes(report["errors"])
    copy = report["verification"]["findings"]["foreign_copies"][0]
    assert copy["owner_branch"] == "feature/search" and copy["matches_forbidden_commit"] == s["S1"]
    assert {"code": "FOREIGN_CHANGE_COPIED", "runbook": "RB-05"}.items() <= next(
        x for x in report["recovery"] if x["code"] == "FOREIGN_CHANGE_COPIED").items()


def test_owner_rebasing_their_own_feature_is_not_blocked(tmp_path, write_data):
    r, s = two_feature_repo(tmp_path)
    r.commit("CHANGELOG.md", "x\n", "main moves on")
    r.switch("feature/payment"); r.git("rebase", "-q", "main")      # P1 was on test as feature/payment
    pay = r.head(); r.switch("main")
    report = validate(r, *release_with(r, s, pay, write_data), RELEASE_ID)
    assert report["status"] == "APPROVED", report["errors"]


def test_rebased_feature_without_new_uat_is_not_the_approved_version(scenario, write_data, monkeypatch):
    repo, s = scenario
    # A rebase within the same second onto an unchanged parent would recreate the approved commit bit for bit.
    # A later committer date makes the rebased commit a different version, as it is in real life.
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2030-01-01T00:00:00Z")
    repo.switch("feature/customer"); repo.git("rebase", "-q", "--force-rebase", "main")
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    assert repo.head() != s["C1"], "the rebase must create a new commit"
    repo.switch(f"{RELEASE_ID}_REBASED", "main")
    repo.merge(s["P2"], "Release: merge PAYMENT 2.3.0"); repo.merge("feature/customer", "Release: merge CUSTOMER")
    repo.switch("main")
    report = validate(repo, *write_data(make_manifest(), make_registry(s)), f"{RELEASE_ID}_REBASED")
    assert report["status"] == "BLOCKED"
    assert {"MISSING_APPROVED_FEATURE", "UNATTRIBUTED_COMMITS"} <= codes(report["errors"])


# --------------------------------------------------------------------------- #
# Force push
# --------------------------------------------------------------------------- #
def test_force_pushed_feature_keeps_the_approved_commit_releasable(scenario, write_data):
    repo, s = scenario
    repo.switch("feature/payment"); repo.git("reset", "-q", "--hard", s["c0"])
    repo.commit("payment.py", "rewritten\n", "PAYMENT: rewritten after force push")
    repo.switch("main")
    data = write_data(make_manifest(), make_registry(s))
    assert validate(repo, *data, RELEASE_ID)["status"] == "APPROVED"   # P2 survives via RS[0-9]* / stage
    assemble(repo, f"{RELEASE_ID}_NEW", ["feature/payment", s["C1"]])
    blocked = validate(repo, *data, f"{RELEASE_ID}_NEW")
    assert blocked["status"] == "BLOCKED" and "UNATTRIBUTED_COMMITS" in codes(blocked["errors"])


def test_force_pushed_stage_removes_uat_evidence_and_blocks(scenario, write_data):
    repo, s = scenario
    repo.switch("stage"); repo.git("reset", "-q", "--hard", s["c0"]); repo.switch("main")
    repo.git("branch", "-D", STAGE_RELEASE_ID)
    report = validate(repo, *write_data(make_manifest(), make_registry(s)), RELEASE_ID)
    assert report["status"] == "BLOCKED" and "UNTESTED_APPROVAL" in codes(report["errors"])


def test_approved_commit_lost_to_a_force_push_fails_closed(scenario, write_data):
    repo, s = scenario
    report = validate(repo, *write_data(make_manifest(), make_registry(s, payment_sha="f" * 40)), RELEASE_ID)
    assert report["status"] == "BLOCKED" and "MISSING_COMMIT" in codes(report["errors"])


# --------------------------------------------------------------------------- #
# Manifest / registry missing, as the workflows call the scripts
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("missing", ["manifest", "registry"])
def test_missing_governance_data_fails_closed_at_the_cli(scenario, write_data, tmp_path, missing):
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    (mpath if missing == "manifest" else rpath).unlink()
    proc = subprocess.run([sys.executable, str(SCRIPTS / "validate_release.py"), "--manifest", str(mpath),
                           "--registry", str(rpath), "--verify-git", "--repo", str(repo.path), "--base-ref", "main",
                           "--release-ref", RELEASE_ID], capture_output=True, text=True)
    assert proc.returncode == 2 and "Required governance file missing" in proc.stderr   # infra error: fails closed
    script = "validate_manifest.py" if missing == "manifest" else "validate_uat_registry.py"
    flag = "--manifest" if missing == "manifest" else "--registry"
    assert subprocess.run([sys.executable, str(SCRIPTS / script), flag, str(tmp_path / "nope")],
                          capture_output=True, text=True).returncode != 0
