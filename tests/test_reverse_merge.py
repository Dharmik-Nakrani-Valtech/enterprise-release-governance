"""Task 4 - Reverse merge governance (test -> feature).

Scenario 1  reverse merge detected; when / who / branch / commit recorded
Scenario 2  hook missing; CI still detects the reverse merge on a fresh clone
Scenario 3  reverse merge exists but cleanup not completed; release blocked
Scenario 4  cleanup conflict; release blocked, audit generated, recovery documented
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import RELEASE_ID, SCRIPTS, make_manifest, make_registry

from detect_test_merge import detect_in_range
from governance_common import RECOVERY_RUNBOOK, AuditLogger, GitRepo
from reverse_merge import NOT_STARTED, REVERTED, REVERTED_WITH_CONFLICT
from test_governance_hardening import entry
from validate_release import run_release_validation

ROOT = Path(__file__).resolve().parent.parent
SHARED = ["test", "stage", "RS-*"]


def codes(messages):
    return {m.split(":")[0].split("/")[-1] for m in messages}


def events(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]


def release_from(repo, s, name, sha):
    """Production release built from main + `sha` (as PAYMENT) + CUSTOMER."""
    repo.switch(name, "main")
    repo.merge(sha, "Release: merge PAYMENT")
    repo.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    repo.switch("main")


def approve_payment(s, sha, version="2.4.0", branch="feature/payment"):
    return make_registry(s, extra=[entry("UAT-0009", "PAYMENT", version, branch, sha, "PASSED",
                                         "2026-11-27T10:00:00Z", approver="uat.lead.b")])


def payment_manifest(version="2.4.0", branch="feature/payment", release=RELEASE_ID):
    return make_manifest(release_branch=release, release_id=release, approved=[
        {"id": "PAYMENT", "version": version, "branch": branch},
        {"id": "CUSTOMER", "version": "1.8.0", "branch": "feature/customer"}])


# --------------------------------------------------------------------------- #
# Scenario 1 - detection records when, who, branch, commit
# --------------------------------------------------------------------------- #
def test_scenario1_reverse_merge_incident_records_when_who_branch_commit(scenario, monkeypatch):
    repo, s = scenario
    monkeypatch.setenv("GITHUB_ACTOR", "ci-bot")
    findings = detect_in_range(GitRepo(repo.path), "main", "feature/payment", integration_branches=SHARED,
                               head_branch="feature/payment")
    merge = next(f for f in findings if f.code == "TEST_MERGE_DETECTED")
    incident = merge.details["incident"]
    assert incident["commit"] == s["M_bad"]                                       # commit
    assert incident["branch"] == "feature/payment" and incident["shared_branch"] == "test"   # branch
    assert incident["merged_by"] == {"name": "Test Bot", "email": "test-bot@example.com"}     # who merged
    assert incident["merged_at"] and incident["committed_at"] and incident["detected_at"].endswith("Z")  # when
    assert incident["detected_by"] == "ci-bot" and incident["detection"] == "pr-validation"
    assert incident["shared_parent"] in repo.git("rev-list", "test").split()
    assert incident["cleanup"] == {"status": NOT_STARTED, "reverts": [], "recovery": "RB-02"}


def test_scenario1_detection_writes_a_reverse_merge_audit_event(scenario, tmp_path):
    repo, s = scenario
    audit_path = tmp_path / "audit.jsonl"
    out = tmp_path / "detect.json"
    proc = subprocess.run([sys.executable, str(SCRIPTS / "detect_test_merge.py"), "--repo", str(repo.path),
                           "--base", "main", "--head", "feature/payment", "--head-branch", "feature/payment",
                           *sum((["--integration-branch", b] for b in SHARED), []),
                           "--audit-file", str(audit_path), "--audit-required", "--output", str(out)],
                          capture_output=True, text=True)
    assert proc.returncode == 1
    recorded = [e for e in events(audit_path) if e["action"] == "REVERSE_MERGE_DETECTED"]
    assert recorded and recorded[0]["result"] == "BLOCKED"
    d = recorded[0]["details"]
    assert {d["commit"], d["branch"], d["merged_by"]["name"]} == {s["M_bad"], "feature/payment", "Test Bot"}
    report = json.loads(out.read_text())
    assert report["reverse_merges"][0]["commit"] == s["M_bad"]
    assert {r["runbook"] for r in report["recovery"]} == {"RB-02"}


def test_scenario1_hook_detection_is_labelled_with_its_source(scenario):
    repo, s = scenario
    findings = detect_in_range(GitRepo(repo.path), "main", "feature/payment", integration_branches=SHARED,
                               head_branch="feature/payment", detection="pre-push")
    assert {f.details["incident"]["detection"] for f in findings if "incident" in f.details} == {"pre-push"}


# --------------------------------------------------------------------------- #
# Scenario 2 - no hooks; CI detects on a fresh clone
# --------------------------------------------------------------------------- #
def test_scenario2_hook_missing_ci_still_detects(scenario, tmp_path):
    repo, s = scenario
    repo.git("config", "core.hooksPath", "/dev/null")              # developer has no hooks at all
    origin = tmp_path / "origin.git"
    repo.git("init", "-q", "--bare", "-b", "main", str(origin))
    repo.git("remote", "add", "origin", str(origin))
    repo.git("push", "-q", "origin", "--all")                       # the contaminated branch reaches the server
    ci = tmp_path / "ci"
    subprocess.run(["git", "clone", "-q", str(origin), str(ci)], check=True)   # fresh runner, no local metadata
    out = tmp_path / "ci.json"
    proc = subprocess.run([sys.executable, str(SCRIPTS / "detect_test_merge.py"), "--repo", str(ci),
                           "--base", "origin/main", "--head", "origin/feature/payment",
                           "--base-branch", "test", "--head-branch", "feature/payment",
                           *sum((["--integration-branch", b] for b in SHARED), []), "--output", str(out)],
                          capture_output=True, text=True)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    incident = json.loads(out.read_text())["reverse_merges"][0]
    assert incident["commit"] == s["M_bad"] and incident["merged_by"]["name"] == "Test Bot"
    assert not (ci / ".git" / "release-governance").exists()        # no hook ran anywhere


# --------------------------------------------------------------------------- #
# Scenario 3 - cleanup not completed: release blocked
# --------------------------------------------------------------------------- #
def test_scenario3_cleanup_not_started_blocks_the_release(scenario, write_data):
    repo, s = scenario
    release_from(repo, s, f"{RELEASE_ID}-NOCLEAN", s["P3"])
    mpath, rpath = write_data(payment_manifest(release=f"{RELEASE_ID}-NOCLEAN"), approve_payment(s, s["P3"]))
    report = run_release_validation(mpath, rpath, verify_git=True, repo_path=repo.path, base_ref="main",
                                    release_ref=f"{RELEASE_ID}-NOCLEAN")
    assert report["status"] == "BLOCKED"
    assert {"TEST_MERGE_IN_APPROVED", "CONTAMINATED_APPROVAL"} <= codes(report["errors"])
    incident = next(i for i in report["reverse_merges"] if i["commit"] == s["M_bad"])
    assert incident["feature"] == "PAYMENT" and incident["cleanup"]["status"] == NOT_STARTED


def test_scenario3_revert_is_not_a_completed_cleanup(scenario, write_data):
    repo, s = scenario
    repo.switch("feature/payment")
    repo.git("revert", "--no-edit", "-m", "1", s["M_bad"])
    reverted = repo.head()
    release_from(repo, s, f"{RELEASE_ID}-REVERTED", reverted)
    mpath, rpath = write_data(payment_manifest(release=f"{RELEASE_ID}-REVERTED"), approve_payment(s, reverted))
    report = run_release_validation(mpath, rpath, verify_git=True, repo_path=repo.path, base_ref="main",
                                    release_ref=f"{RELEASE_ID}-REVERTED")
    assert report["status"] == "BLOCKED"
    incident = next(i for i in report["reverse_merges"] if i["commit"] == s["M_bad"])
    assert incident["cleanup"]["status"] == REVERTED and incident["cleanup"]["reverts"] == [reverted]
    assert incident["cleanup"]["recovery"] == "RB-04"


def test_scenario3_deleting_the_files_by_hand_is_not_a_cleanup(scenario, write_data):
    repo, s = scenario
    repo.switch("feature/payment")
    repo.git("rm", "-q", "reporting.py", "debug.cfg")
    repo.git("commit", "-q", "-m", "PAYMENT: remove files that came from test")
    tidied = repo.head()
    release_from(repo, s, f"{RELEASE_ID}-TIDIED", tidied)
    mpath, rpath = write_data(payment_manifest(release=f"{RELEASE_ID}-TIDIED"), approve_payment(s, tidied))
    report = run_release_validation(mpath, rpath, verify_git=True, repo_path=repo.path, base_ref="main",
                                    release_ref=f"{RELEASE_ID}-TIDIED")
    assert report["status"] == "BLOCKED"
    assert next(i for i in report["reverse_merges"] if i["commit"] == s["M_bad"])["cleanup"]["status"] == NOT_STARTED


def test_scenario3_completed_cleanup_rebuild_and_re_uat_is_approved(scenario, write_data):
    repo, s = scenario
    repo.switch("feature/payment-v2", s["P2"])                     # last clean, approved commit
    repo.git("cherry-pick", s["P3"])                               # only the developer's own work
    rebuilt = repo.head()
    repo.switch("RS-2026-11-26", "main"); repo.merge(rebuilt, "Stage release: merge PAYMENT 2.4.0")
    repo.switch("stage"); repo.merge("RS-2026-11-26", "Merge branch 'RS-2026-11-26' into stage")
    release_from(repo, s, f"{RELEASE_ID}-CLEAN", rebuilt)
    mpath, rpath = write_data(payment_manifest(branch="feature/payment-v2", release=f"{RELEASE_ID}-CLEAN"),
                              approve_payment(s, rebuilt, branch="feature/payment-v2"))
    report = run_release_validation(mpath, rpath, verify_git=True, repo_path=repo.path, base_ref="main",
                                    release_ref=f"{RELEASE_ID}-CLEAN")
    assert report["status"] == "APPROVED", report["errors"]
    assert report.get("reverse_merges", []) == [] and report["recovery"] == []


# --------------------------------------------------------------------------- #
# Scenario 4 - cleanup conflict: blocked, audited, recovery documented
# --------------------------------------------------------------------------- #
@pytest.fixture
def conflicted_cleanup(scenario):
    """After the bad merge the developer edited reporting.py (from test); reverting the merge then conflicts
    (modify/delete) and the developer resolves it by keeping their version."""
    repo, s = scenario
    repo.switch("feature/payment")
    s["P4"] = repo.commit("reporting.py", "v2 patched by payment team\n", "PAYMENT: patch report export")
    proc = subprocess.run(["git", "revert", "-m", "1", s["M_bad"]], cwd=repo.path, capture_output=True, text=True)
    assert proc.returncode != 0 and "conflict" in (proc.stdout + proc.stderr).lower()
    repo.git("add", "reporting.py")
    repo.git("-c", "core.editor=true", "revert", "--continue")
    s["R_conflict"] = repo.head()
    repo.switch("main")
    return repo, s


def test_scenario4_cleanup_conflict_is_recognised(conflicted_cleanup):
    repo, s = conflicted_cleanup
    findings = detect_in_range(GitRepo(repo.path), "main", "feature/payment", integration_branches=SHARED,
                               head_branch="feature/payment")
    cleanup = next(f for f in findings if f.code == "TEST_MERGE_DETECTED").details["incident"]["cleanup"]
    assert cleanup["status"] == REVERTED_WITH_CONFLICT
    assert cleanup["reverts"] == [s["R_conflict"]] and "reporting.py" in cleanup["paths_not_restored"]


def test_scenario4_cleanup_conflict_blocks_release_audits_and_points_to_recovery(conflicted_cleanup, write_data,
                                                                                  tmp_path):
    repo, s = conflicted_cleanup
    release_from(repo, s, f"{RELEASE_ID}-CONFLICT", s["R_conflict"])
    mpath, rpath = write_data(payment_manifest(release=f"{RELEASE_ID}-CONFLICT"), approve_payment(s, s["R_conflict"]))
    audit_path = tmp_path / "release.jsonl"
    report = run_release_validation(mpath, rpath, verify_git=True, repo_path=repo.path, base_ref="main",
                                    release_ref=f"{RELEASE_ID}-CONFLICT",
                                    audit=AuditLogger(audit_path, required=True, source="test"))
    # Release blocked
    assert report["status"] == "BLOCKED"
    incident = next(i for i in report["reverse_merges"] if i["commit"] == s["M_bad"])
    assert incident["cleanup"]["status"] == REVERTED_WITH_CONFLICT
    # Audit generated: the incident and the block, with the recovery reference
    recorded = events(audit_path)
    assert any(e["action"] == "REVERSE_MERGE_DETECTED" and e["details"]["cleanup"]["status"] == REVERTED_WITH_CONFLICT
               for e in recorded)
    blocked = next(e for e in recorded if e["action"] == "RELEASE_BLOCKED")
    assert {"RB-04"} <= {r["runbook"] for r in blocked["details"]["recovery"]}
    assert blocked["details"]["reverse_merges"][0]["merged_by"]["name"] == "Test Bot"
    # Recovery documented: every referenced runbook entry exists
    assert {"RB-04"} <= {r["runbook"] for r in report["recovery"]}


def test_scenario4_recovery_after_a_cleanup_conflict_is_approved(conflicted_cleanup, write_data):
    repo, s = conflicted_cleanup
    repo.switch("feature/payment-v2", s["P2"])
    repo.git("cherry-pick", s["P3"])               # own work only; P4 patched the other team's file - left out
    rebuilt = repo.head()
    repo.switch("RS-2026-11-27", "main"); repo.merge(rebuilt, "Stage release: merge PAYMENT 2.4.0")
    repo.switch("stage"); repo.merge("RS-2026-11-27", "Merge branch 'RS-2026-11-27' into stage")
    release_from(repo, s, f"{RELEASE_ID}-RECOVERED", rebuilt)
    mpath, rpath = write_data(payment_manifest(branch="feature/payment-v2", release=f"{RELEASE_ID}-RECOVERED"),
                              approve_payment(s, rebuilt, branch="feature/payment-v2"))
    report = run_release_validation(mpath, rpath, verify_git=True, repo_path=repo.path, base_ref="main",
                                    release_ref=f"{RELEASE_ID}-RECOVERED")
    assert report["status"] == "APPROVED", report["errors"]


def test_every_recovery_reference_exists_in_the_runbook():
    runbook = (ROOT / "docs" / "operations-runbook.md").read_text(encoding="utf-8")
    for code, (rb, _) in RECOVERY_RUNBOOK.items():
        assert f"## {rb} " in runbook, f"{code} points to {rb}, which the runbook does not have"
