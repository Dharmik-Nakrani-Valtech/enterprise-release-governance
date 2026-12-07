"""Release validation engine, verification algorithm, test-merge detection and scenarios A-D."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import RELEASE_ID, GitSandbox, make_manifest, make_registry

from create_audit_report import build_report
from detect_test_merge import check_branch_pair, detect_in_range
from governance_common import AuditLogger, GitRepo, GovernanceError, verify_chain
from build_traceability import build_traceability
from validate_release import run_release_validation

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def codes(errors):
    return {e.split(":")[0].split("/")[-1] for e in errors}


def validate(repo, mpath, rpath, release_ref, audit=None, **kw):
    return run_release_validation(mpath, rpath, verify_git=True, repo_path=repo.path,
                                  base_ref="main", release_ref=release_ref, audit=audit, **kw)


# --------------------------------------------------------------------------- #
# Valid / invalid releases
# --------------------------------------------------------------------------- #
def test_valid_release_is_approved_and_proof_holds(scenario, write_data):
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}")
    assert report["status"] == "APPROVED", report["errors"]
    proof = report["verification"]["proof"]
    assert proof["holds"] is True
    assert proof["release_digest"] == proof["expected_digest"]
    assert report["verification"]["sets"]["assembly_merges"] == 2


def test_scenario_a_contaminated_release_is_blocked(scenario, write_data):
    """PAYMENT passed, REPORTING failed, test was merged into feature/payment."""
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}-BAD")
    assert report["status"] == "BLOCKED"
    found = codes(report["errors"])
    assert {"REJECTED_CONTENT_INCLUDED", "TEST_ARTIFACTS_INCLUDED", "UNATTRIBUTED_COMMITS"} <= found
    leaked = {c["sha"] for c in report["verification"]["findings"]["rejected_included"]["REPORTING"]}
    assert {s["R1"], s["R2"]} <= leaked
    test_leak = {c["sha"] for c in report["verification"]["findings"]["test_artifacts_included"]}
    assert s["T1"] in test_leak and s["Mr"] in test_leak
    assert report["verification"]["proof"]["holds"] is False


def test_scenario_a_detection_of_test_merge(scenario):
    repo, s = scenario
    findings = detect_in_range(GitRepo(repo.path), "main", "feature/payment", head_branch="feature/payment")
    by_code = {f.code for f in findings}
    assert "TEST_MERGE_DETECTED" in by_code
    assert any(f.commit == s["M_bad"] for f in findings if f.code == "TEST_MERGE_DETECTED")
    assert "TEST_ONLY_COMMITS" in by_code  # T1 temporary debug code
    clean = detect_in_range(GitRepo(repo.path), "main", "feature/customer", head_branch="feature/customer")
    assert not [f for f in clean if f.severity in ("CRITICAL", "HIGH")]


def test_test_only_commits_not_masked_by_another_contaminated_feature(scenario):
    """A second feature branch that also contains the test merge must not hide temporary test code."""
    repo, s = scenario
    repo.git("branch", "feature/payment-copy", "feature/payment")
    findings = detect_in_range(GitRepo(repo.path), "main", "feature/payment", head_branch="feature/payment")
    only = [f for f in findings if f.code == "TEST_ONLY_COMMITS"]
    assert only and s["T1"] in only[0].details["commits"]


def test_scenario_a_detection_by_message_without_test_ref(scenario, tmp_path):
    """A clone without the test branch still flags the merge by its subject line."""
    repo, s = scenario
    clone = GitSandbox(tmp_path / "partial")
    repo.git("clone", "-q", "--single-branch", "--branch", "feature/payment", str(repo.path), str(clone.path),
             cwd=tmp_path)
    findings = detect_in_range(GitRepo(clone.path), s["c0"], "HEAD", head_branch="feature/payment")
    assert {"TEST_MERGE_MESSAGE", "INTEGRATION_REF_UNAVAILABLE"} <= {f.code for f in findings}


def test_branch_policy_blocks_test_into_feature():
    assert check_branch_pair("feature/payment", "test")[0].code == "FORBIDDEN_BRANCH_FLOW"
    assert check_branch_pair("main", "feature/payment")[0].code == "FORBIDDEN_BRANCH_FLOW"
    assert check_branch_pair("main", "RP-2026-12-01") == []
    assert check_branch_pair("test", "feature/payment") == []
    assert check_branch_pair("feature/payment", "main") == []
    assert check_branch_pair("feature/payment", "feature/payment/api") == []
    assert check_branch_pair("feature/payment", "feature/reporting")[0].code == "FOREIGN_FEATURE_FLOW"


def test_rejected_feature_listed_as_approved_is_blocked(scenario, write_data):
    repo, s = scenario
    approved = [{"id": "PAYMENT", "version": "2.3.0"}, {"id": "REPORTING", "version": "1.1.0"}]
    mpath, rpath = write_data(make_manifest(approved=approved, rejected=[]), make_registry(s))
    report = run_release_validation(mpath, rpath)
    assert report["status"] == "BLOCKED"
    assert "FAILED_UAT" in codes(report["errors"])


def test_missing_uat_and_unknown_feature_are_blocked(scenario, write_data):
    repo, s = scenario
    approved = [{"id": "PAYMENT", "version": "9.9.9"}, {"id": "BILLING", "version": "1.0.0"}]
    mpath, rpath = write_data(make_manifest(approved=approved), make_registry(s))
    report = run_release_validation(mpath, rpath)
    assert {"MISSING_UAT", "UNKNOWN_FEATURE"} <= codes(report["errors"])


def test_manifest_registry_sha_conflict_is_blocked(scenario, write_data):
    repo, s = scenario
    approved = [{"id": "PAYMENT", "version": "2.3.0", "commit_sha": s["P3"]}]
    mpath, rpath = write_data(make_manifest(approved=approved), make_registry(s))
    assert "CONFLICT" in codes(run_release_validation(mpath, rpath)["errors"])


def test_segregation_of_duties(scenario, write_data):
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(created_by="uat.lead.a"), make_registry(s))
    assert "SEGREGATION" in codes(run_release_validation(mpath, rpath)["errors"])


def test_registry_failed_feature_is_auto_rejected(scenario, write_data):
    """Even if the release manager forgets to list REPORTING as rejected it stays forbidden."""
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(rejected=[]), make_registry(s))
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}-BAD")
    assert "REJECTED_CONTENT_INCLUDED" in codes(report["errors"])
    assert any(w.startswith("AUTO_REJECTED") for w in report["warnings"])


def test_missing_approved_feature_blocks(scenario, write_data):
    repo, s = scenario
    repo.switch("RP-2026-12-01-PARTIAL", "main")
    repo.merge(s["P2"], "Release: merge PAYMENT only")
    repo.switch("main")
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    report = validate(repo, mpath, rpath, "RP-2026-12-01-PARTIAL")
    assert "MISSING_APPROVED_FEATURE" in codes(report["errors"])


def test_direct_commit_on_release_branch_is_unattributed(scenario, write_data):
    repo, s = scenario
    repo.switch(f"{RELEASE_ID}")
    repo.commit("hack.py", "x\n", "quick fix directly on release branch")
    repo.switch("main")
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}")
    assert "UNATTRIBUTED_COMMITS" in codes(report["errors"])


def test_manifest_commit_on_release_branch_is_governance_not_unattributed(scenario, write_data):
    repo, s = scenario
    repo.switch(f"{RELEASE_ID}")
    gov = repo.commit("release-data/release-manifest.yaml", "release_id: RP-2026-12-01\n", "Release manifest")
    repo.switch("main")
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}")
    assert report["status"] == "APPROVED", report["errors"]
    assert report["verification"]["governance_commits"][0]["sha"] == gov
    assert report["verification"]["proof"]["holds"] is True


def test_mixed_governance_and_code_commit_is_unattributed(scenario, write_data):
    repo, s = scenario
    repo.switch(f"{RELEASE_ID}")
    (repo.path / "release-data").mkdir(exist_ok=True)
    (repo.path / "release-data" / "release-manifest.yaml").write_text("x: 1\n", encoding="utf-8")
    (repo.path / "payment.py").write_text("smuggled\n", encoding="utf-8")
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "manifest + smuggled code")
    repo.switch("main")
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}")
    assert "UNATTRIBUTED_COMMITS" in codes(report["errors"])


def test_cherry_picked_rejected_change_is_detected(scenario, write_data):
    repo, s = scenario
    repo.switch("feature/payment-sneaky", s["P2"])
    repo.git("cherry-pick", s["R1"])
    sneaky = repo.head()
    repo.switch("RP-2026-12-01-SNEAKY", "main")
    repo.merge(sneaky, "Release: merge PAYMENT")
    repo.merge(s["C1"], "Release: merge CUSTOMER")
    repo.switch("main")
    registry = make_registry(s, payment_sha=sneaky)
    mpath, rpath = write_data(make_manifest(), registry)
    report = validate(repo, mpath, rpath, "RP-2026-12-01-SNEAKY")
    assert "CHERRY_PICKED_FORBIDDEN_CHANGE" in codes(report["errors"])


def test_missing_integration_ref_fails_closed(scenario, write_data):
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(integration_branches=["test", "does-not-exist"]), make_registry(s))
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}")
    assert report["status"] == "BLOCKED"
    assert any("does-not-exist" in e for e in report["errors"])


# --------------------------------------------------------------------------- #
# Scenario B - fresh clone on the Release Manager workstation
# --------------------------------------------------------------------------- #
def test_scenario_b_fresh_clone_without_local_metadata(scenario, write_data, tmp_path):
    repo, s = scenario
    clone = tmp_path / "release-manager-clone"
    repo.git("clone", "-q", "--no-local", str(repo.path), str(clone), cwd=tmp_path)
    assert not (clone / ".git" / "release-governance").exists()  # no local hook metadata
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    good = run_release_validation(mpath, rpath, verify_git=True, repo_path=clone,
                                  release_ref=f"origin/{RELEASE_ID}")
    bad = run_release_validation(mpath, rpath, verify_git=True, repo_path=clone,
                                 release_ref=f"origin/{RELEASE_ID}-BAD")
    assert good["status"] == "APPROVED", good["errors"]
    assert good["verification"]["base_ref"] == "refs/remotes/origin/main"
    assert bad["status"] == "BLOCKED"
    assert "REJECTED_CONTENT_INCLUDED" in codes(bad["errors"])


def test_shallow_clone_is_rejected(scenario, write_data, tmp_path):
    repo, s = scenario
    clone = tmp_path / "shallow"
    repo.git("clone", "-q", "--depth", "1", "--no-single-branch", f"file://{repo.path.as_posix()}", str(clone),
             cwd=tmp_path)
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    report = run_release_validation(mpath, rpath, verify_git=True, repo_path=clone,
                                    release_ref=f"origin/{RELEASE_ID}")
    assert report["status"] == "BLOCKED"


# --------------------------------------------------------------------------- #
# Scenario C - cleanup conflict: revert of the bad merge, then re-approval
# --------------------------------------------------------------------------- #
def test_scenario_c_revert_cleanup_is_still_blocked_then_recovered(scenario, write_data, tmp_path):
    repo, s = scenario
    repo.switch("feature/payment")
    repo.git("revert", "--no-edit", "-m", "1", s["M_bad"])
    reverted = repo.head()
    repo.switch("main")
    # UAT re-approves the "cleaned" branch as 2.4.0 - history still carries REPORTING + test commits
    extra = [{"entry_id": "UAT-0004", "feature_id": "PAYMENT", "version": "2.4.0", "branch": "feature/payment",
              "commit_sha": reverted, "status": "PASSED", "timestamp": "2026-11-26T10:00:00Z",
              "approver": {"id": "uat.lead.a", "name": "UAT Lead", "role": "UAT Lead"},
              "evidence": [{"type": "sign-off", "uri": "https://evidence.example.com/UAT-0004"}]}]
    repo.switch("RP-2026-12-01-CLEANUP", "main")
    repo.merge(reverted, "Release: merge PAYMENT 2.4.0")
    repo.merge(s["C1"], "Release: merge CUSTOMER")
    repo.switch("main")
    approved = [{"id": "PAYMENT", "version": "2.4.0"}, {"id": "CUSTOMER", "version": "1.8.0"}]
    mpath, rpath = write_data(make_manifest(approved=approved), make_registry(s, extra=extra))
    audit = AuditLogger(tmp_path / "audit" / "scenario-c.jsonl", required=True)
    blocked = validate(repo, mpath, rpath, "RP-2026-12-01-CLEANUP", audit=audit)
    assert blocked["status"] == "BLOCKED"
    assert {"CONTAMINATED_APPROVAL", "TEST_MERGE_IN_APPROVED"} <= codes(blocked["errors"])
    assert any(e["action"] == "RELEASE_BLOCKED" for e in audit.events)

    # Recovery: rebuild from last clean approved SHA, cherry-pick own post-merge work, re-UAT.
    repo.switch("feature/payment-v2", s["P2"])
    repo.git("cherry-pick", s["P3"])
    clean = repo.head()
    # The rebuilt commit goes through Stage again for UAT (new stage release), then into Production.
    repo.switch("RS-2026-11-26", "main")
    repo.merge(clean, "Stage release: merge PAYMENT 2.4.1")
    repo.switch("stage")
    repo.merge("RS-2026-11-26", "Merge branch 'RS-2026-11-26' into stage")
    repo.switch("RP-2026-12-01-RECOVERED", "main")
    repo.merge(clean, "Release: merge PAYMENT 2.4.1")
    repo.merge(s["C1"], "Release: merge CUSTOMER")
    repo.switch("main")
    extra.append({**extra[0], "entry_id": "UAT-0005", "version": "2.4.1", "branch": "feature/payment-v2",
                  "commit_sha": clean, "timestamp": "2026-11-27T10:00:00Z",
                  "evidence": [{"type": "sign-off", "uri": "https://evidence.example.com/UAT-0005"}]})
    approved = [{"id": "PAYMENT", "version": "2.4.1"}, {"id": "CUSTOMER", "version": "1.8.0"}]
    mpath, rpath = write_data(make_manifest(approved=approved), make_registry(s, extra=extra))
    recovered = validate(repo, mpath, rpath, "RP-2026-12-01-RECOVERED", audit=audit)
    assert recovered["status"] == "APPROVED", recovered["errors"]
    assert not verify_chain([json.loads(l) for l in (tmp_path / "audit" / "scenario-c.jsonl").read_text().splitlines()])


# --------------------------------------------------------------------------- #
# Scenario D - hooks removed: central CLI (what GitHub Actions runs) still blocks
# --------------------------------------------------------------------------- #
def test_scenario_d_hooks_removed_ci_still_blocks(scenario, write_data, tmp_path):
    repo, s = scenario
    empty_hooks = tmp_path / "no-hooks"
    empty_hooks.mkdir()
    repo.git("config", "core.hooksPath", str(empty_hooks))
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    out = tmp_path / "gate.json"
    proc = subprocess.run([sys.executable, str(SCRIPTS / "validate_release.py"), "--manifest", str(mpath),
                           "--registry", str(rpath), "--verify-git", "--repo", str(repo.path),
                           "--base-ref", "main", "--release-ref", f"{RELEASE_ID}-BAD",
                           "--audit-file", str(tmp_path / "gate.jsonl"), "--audit-required",
                           "--output", str(out)], capture_output=True, text=True)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert json.loads(out.read_text())["status"] == "BLOCKED"
    detect = subprocess.run([sys.executable, str(SCRIPTS / "detect_test_merge.py"), "--repo", str(repo.path),
                             "--base", "main", "--head", "feature/payment", "--head-branch", "feature/payment"],
                            capture_output=True, text=True)
    assert detect.returncode == 1


# --------------------------------------------------------------------------- #
# Audit + traceability
# --------------------------------------------------------------------------- #
def test_audit_report_and_tamper_detection(scenario, write_data, tmp_path):
    repo, s = scenario
    log = tmp_path / "audit" / "run.jsonl"
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    validate(repo, mpath, rpath, f"{RELEASE_ID}-BAD", audit=AuditLogger(log, required=True))
    report = build_report([log], RELEASE_ID)
    assert report["summary"]["integrity_ok"] and report["summary"]["final_decision"] == "BLOCKED"
    event = report["events"][0]
    assert {"timestamp", "user", "feature", "version", "approval", "release", "action"} <= set(event)
    lines = log.read_text().splitlines()
    tampered = json.loads(lines[1])
    tampered["result"] = "TAMPERED-" + str(tampered["result"])
    lines[1] = json.dumps(tampered)
    log.write_text("\n".join(lines) + "\n")
    assert build_report([log])["summary"]["integrity_ok"] is False


def test_audit_failure_fails_closed(tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    with pytest.raises(GovernanceError):
        AuditLogger(blocker / "audit.jsonl", required=True).log("X", "INFO")


def test_traceability_complete_and_incomplete(scenario, write_data):
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    git = GitRepo(repo.path)
    ok = build_traceability(mpath, rpath, git, f"{RELEASE_ID}",
                            deployment={"id": "dep-1", "environment": "production"})
    assert ok["valid"], ok["errors"]
    chain = ok["chains"][0]
    assert chain["approver"]["id"] == "uat.lead.a" and chain["pull_requests"][0]["number"] == 101
    no_deploy = build_traceability(mpath, rpath, git, f"{RELEASE_ID}")
    assert not no_deploy["valid"]
    wrong_commit = build_traceability(mpath, rpath, git, "main", deployment={"id": "dep-1"})
    assert any("feature_in_production_commit" in e for e in wrong_commit["errors"])


def test_git_wrapper_refuses_destructive_commands(scenario):
    repo, _ = scenario
    with pytest.raises(GovernanceError):
        GitRepo(repo.path)._run(["reset", "--hard"])
