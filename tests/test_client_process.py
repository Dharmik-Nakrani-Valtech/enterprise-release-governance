"""The client's real branching and release process, plus regression tests for the attacks found in review.

Process:
    main -> feature/*                                   development
    feature/* -> test                                   QA (shared Test environment)
    stage + selected feature commits -> RSDDMMYYYY -> stage    Stage release (cut from stage); UAT runs on Stage
    main + UAT-approved feature commits -> RPDDMMYYYY -> main  Production release

Attacks marked xfail(strict=True) are KNOWN GAPS: they still succeed today. strict=True makes the suite fail
the day they start being caught, so the documentation can be updated - they are never silently "passing".
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from conftest import RELEASE_ID, STAGE_RELEASE_ID, GitSandbox, make_manifest, make_registry

from check_feature_records import check_feature_records
from detect_test_merge import check_branch_pair, detect_in_range
from governance_common import GitRepo
from validate_manifest import validate_manifest_data
from validate_release import run_release_validation
from test_governance_hardening import _registry, entry


def codes(errors):
    return {e.split(":")[0].split("/")[-1] for e in errors}


def validate(repo, mpath, rpath, ref, base_ref="main", **kw):
    return run_release_validation(mpath, rpath, verify_git=True, repo_path=repo.path, base_ref=base_ref,
                                  release_ref=ref, **kw)


def deploy_to_stage(repo: GitSandbox, rs_name: str, shas: list[str]) -> None:
    """Stage release: RS branch cut from stage (created from main if missing) + selected commits, merged into stage."""
    try:
        repo.switch("stage")
    except RuntimeError:
        repo.switch("stage", "main")
    repo.switch(rs_name, "stage")
    for sha in shas:
        repo.merge(sha, f"Stage release: merge {sha[:8]}")
    repo.switch("stage")
    repo.merge(rs_name, f"Merge branch '{rs_name}' into stage")
    repo.switch("main")


def assemble(repo: GitSandbox, name: str, shas: list[str]) -> None:
    repo.switch(name, "main")
    for sha in shas:
        repo.merge(sha, f"Release: merge {sha[:8]}")
    repo.switch("main")


# --------------------------------------------------------------------------- #
# Branch policy of the real process
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("base,head,allowed", [
    ("main", "RP01122026", True),
    ("main", "RP01122026_HF1", True),
    ("stage", "RS19112026", True),
    ("test", "feature/payment", True),
    ("RS19112026", "feature/payment", True),
    ("RP01122026", "feature/payment", True),
    ("main", "feature/payment", False),       # features never go straight to main
    ("main", "RS19112026", False),         # a Stage release is not a Production release
    ("main", "stage", False),
    ("stage", "RP01122026", False),
    ("stage", "feature/payment", False),
    ("RP01122026", "RS19112026", False),  # RS contains features that may fail UAT
    ("RP01122026", "stage", False),
    ("RP01122026", "test", False),
    ("RS19112026", "test", False),
    ("feature/payment", "test", False),
    ("feature/payment", "stage", False),
    ("feature/payment", "RS19112026", False),
])
def test_branch_policy_of_the_client_process(base, head, allowed):
    findings = check_branch_pair(base, head)
    assert (findings == []) is allowed, findings


@pytest.mark.parametrize("base,head,allowed", [
    # Confirmed flow (CI_Release_Branches_Proposal): RS is cut from stage, RP from main.
    ("RS19112026", "stage", True),                          # bring the Stage release up to date with stage
    ("RS19112026", "main", True),
    ("RP01122026", "main", True),
    ("RP01122026", "stage", False),
    # Feature branches keep the team's free-form names.
    ("test", "feature_us_2401345", True),
    ("test", "us_2408262_apex_ppap", True),
    ("RS19112026", "feature_us_2401345", True),
    ("RP01122026", "add_salesforce_tables", True),
    ("feature_us_2401345", "test", False),
    ("feature_us_2401345", "stage", False),
    ("feature_us_2401345", "RS19112026", False),
    ("feature_us_2401345", "main", True),
    # Release names: RS/RP + DDMMYYYY, optional _suffix; anything else cannot reach stage or main.
    ("stage", "RS18112026_framework_changes", True),
    ("main", "RP14122026_HOTFIX", True),
    ("main", "RP_HOTFIX_26112026", False),
    ("main", "RP_26112026_code_standardizing", False),
    ("stage", "Rs18112026-framework-changes-bug-fix", False),
    ("stage", "RS_2413601", False),
    ("main", "RP32122026", False),                          # not a real date
    ("main", "RP1412202", False),                           # 7 digits
])
def test_branch_policy_of_the_confirmed_flow(base, head, allowed):
    findings = check_branch_pair(base, head)
    assert (findings == []) is allowed, findings


def test_free_form_feature_branch_that_merged_test_is_detected(scenario):
    repo, s = scenario
    repo.switch("us_2408262_apex_ppap", "main")
    repo.commit("apex.py", "x = 1\n", "APEX: ppap")
    repo.merge("test", "Merge branch 'test' into us_2408262_apex_ppap")
    repo.switch("main")
    findings = detect_in_range(GitRepo(repo.path), "main", "us_2408262_apex_ppap", head_branch="us_2408262_apex_ppap")
    assert {"TEST_MERGE_DETECTED", "TEST_ONLY_COMMITS"} <= {f.code for f in findings}


def test_stage_release_cut_from_stage_and_updated_from_stage_is_approved(scenario, write_data):
    """RS cut from stage, stage merged in again after another Stage release: stage is the base, not foreign."""
    repo, s = scenario
    repo.switch("feature_us_2401345", "main")
    s["F1"] = repo.commit("invoice.py", "invoice = True\n", "INVOICE: add invoice export")
    repo.switch("RS20112026", "stage")                       # cut from stage
    repo.switch("RS19112026_hotfix", "stage")                # meanwhile another Stage release reaches stage
    repo.merge(s["C1"], "Stage release: re-deploy CUSTOMER")
    repo.switch("stage")
    repo.merge("RS19112026_hotfix", "Merge branch 'RS19112026_hotfix' into stage")
    repo.switch("RS20112026")
    repo.merge("stage", "Merge branch 'stage' into RS20112026")     # allowed: brings the RS up to date
    repo.merge(s["F1"], "Merge remote-tracking branch 'origin/feature_us_2401345' into RS20112026")
    repo.switch("main")
    registry = _pending_registry(s)
    registry["entries"].append(entry("UAT-0010", "INVOICE", "1.0.0", "feature_us_2401345", s["F1"], "PENDING",
                                     "2026-11-19T10:00:00Z"))
    manifest = make_manifest(release_id="RS20112026", release_branch="RS20112026", target_environment="stage",
                             approved=[{"id": "INVOICE", "version": "1.0.0"}], rejected=[])
    assert manifest["base_branch"] == "stage" and "stage" not in manifest["integration_branches"]
    mpath, rpath = write_data(manifest, registry)
    report = validate(repo, mpath, rpath, "RS20112026", base_ref="stage", expected_target="stage",
                      expected_release_branch="RS20112026")
    assert report["status"] == "APPROVED", report["errors"]
    assert check_branch_pair("RS20112026", "stage") == []
    assert detect_in_range(GitRepo(repo.path), "stage", "RS20112026", head_branch="RS20112026") == []

    # The same Stage release with test merged in is blocked.
    repo.switch("RS20112026")
    repo.merge("test", "Merge branch 'test' into RS20112026")
    repo.switch("main")
    report = validate(repo, mpath, rpath, "RS20112026", base_ref="stage", expected_target="stage")
    assert report["status"] == "BLOCKED"
    assert "TEST_ARTIFACTS_INCLUDED" in codes(report["errors"])


def test_release_manifest_base_and_name_follow_the_confirmed_flow():
    wrong_base = make_manifest(release_id=STAGE_RELEASE_ID, release_branch=STAGE_RELEASE_ID,
                               target_environment="stage", base_branch="main", integration_branches=["test"])
    assert any(e.startswith("BASE:") for e in validate_manifest_data(wrong_base)[0].errors)
    bad_date = make_manifest(release_id="RP32122026", release_branch="RP32122026")
    assert any("real date" in e for e in validate_manifest_data(bad_date)[0].errors)
    suffixed = make_manifest(release_id="RP14122026_HOTFIX", release_branch="RP14122026_HOTFIX")
    assert validate_manifest_data(suffixed)[0].valid, validate_manifest_data(suffixed)[0].errors


def test_manifest_naming_follows_rs_rp_branches():
    stage = make_manifest(release_id=STAGE_RELEASE_ID, release_branch=STAGE_RELEASE_ID, target_environment="stage")
    assert validate_manifest_data(stage)[0].valid
    mismatch = make_manifest(release_branch="RP02122026")
    assert any(e.startswith("NAMING:") for e in validate_manifest_data(mismatch)[0].errors)
    wrong_target = make_manifest(release_id=STAGE_RELEASE_ID, release_branch=STAGE_RELEASE_ID)   # RS -> production
    assert any(e.startswith("SCHEMA:") for e in validate_manifest_data(wrong_target)[0].errors)
    old_style = make_manifest(release_branch=f"release/{RELEASE_ID}")
    assert not validate_manifest_data(old_style)[0].valid


def test_stage_merged_into_feature_is_detected(scenario):
    repo, s = scenario
    repo.switch("feature/customer")
    repo.merge("stage", "Merge branch 'stage' into feature/customer")
    repo.switch("main")
    found = {f.code for f in detect_in_range(GitRepo(repo.path), "main", "feature/customer",
                                             head_branch="feature/customer")}
    assert "TEST_MERGE_DETECTED" in found


# --------------------------------------------------------------------------- #
# Stage release (RS) and Production release (RP)
# --------------------------------------------------------------------------- #
def _pending_registry(s):
    return _registry(
        entry("UAT-0001", "PAYMENT", "2.3.0", "feature/payment", s["P2"], "PENDING", "2026-11-18T10:00:00Z"),
        entry("UAT-0002", "CUSTOMER", "1.8.0", "feature/customer", s["C1"], "PENDING", "2026-11-18T10:00:00Z",
              approver="uat.lead.b"),
        entry("UAT-0003", "REPORTING", "1.1.0", "feature/reporting", s["R2"], "PENDING", "2026-11-18T10:00:00Z"),
    )


def _stage_manifest(**kw):
    selected = [{"id": "PAYMENT", "version": "2.3.0"}, {"id": "CUSTOMER", "version": "1.8.0"},
                {"id": "REPORTING", "version": "1.1.0"}]
    return make_manifest(release_id=STAGE_RELEASE_ID, release_branch=STAGE_RELEASE_ID, target_environment="stage",
                         approved=selected, rejected=[], **kw)


def test_stage_release_deploys_selected_pending_features_for_uat(scenario, write_data):
    repo, s = scenario
    mpath, rpath = write_data(_stage_manifest(), _pending_registry(s))
    report = validate(repo, mpath, rpath, STAGE_RELEASE_ID, expected_target="stage",
                      expected_release_branch=STAGE_RELEASE_ID)
    assert report["status"] == "APPROVED", report["errors"]
    assert {d["feature"]: d["decision"] for d in report["features"]} == {
        "PAYMENT": "SELECTED_FOR_UAT", "CUSTOMER": "SELECTED_FOR_UAT", "REPORTING": "SELECTED_FOR_UAT"}


def test_stage_release_cannot_contain_a_failed_feature_or_one_without_record(scenario, write_data):
    repo, s = scenario
    registry = _pending_registry(s)
    registry["entries"][2] = entry("UAT-0003", "REPORTING", "1.1.0", "feature/reporting", s["R2"], "FAILED",
                                   "2026-11-18T10:00:00Z")
    mpath, rpath = write_data(_stage_manifest(), registry)
    assert "FAILED_UAT" in codes(validate(repo, mpath, rpath, STAGE_RELEASE_ID)["errors"])
    registry["entries"] = registry["entries"][:2]
    mpath, rpath = write_data(_stage_manifest(), registry)
    assert "UNKNOWN_FEATURE" in codes(validate(repo, mpath, rpath, STAGE_RELEASE_ID)["errors"])


def test_production_release_from_uat_on_stage_is_approved(scenario, write_data):
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    report = validate(repo, mpath, rpath, RELEASE_ID, expected_target="production", expected_release_branch=RELEASE_ID)
    assert report["status"] == "APPROVED", report["errors"]
    assert report["verification"]["proof"]["holds"] is True


def test_production_requires_the_approved_commit_to_have_been_on_stage(scenario, write_data):
    repo, s = scenario
    repo.switch("feature/search", "main")
    s1 = repo.commit("search.py", "v1\n", "SEARCH: search")
    repo.switch("main")
    assemble(repo, f"{RELEASE_ID}_SEARCH", [s["P2"], s["C1"], s1])
    approved = [{"id": "PAYMENT", "version": "2.3.0"}, {"id": "CUSTOMER", "version": "1.8.0"},
                {"id": "SEARCH", "version": "1.0.0"}]
    registry = make_registry(s, extra=[entry("UAT-0009", "SEARCH", "1.0.0", "feature/search", s1, "PASSED",
                                             "2026-11-24T10:00:00Z", approver="uat.lead.c")])
    mpath, rpath = write_data(make_manifest(approved=approved), registry)
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}_SEARCH")
    assert report["status"] == "BLOCKED"
    assert "UNTESTED_APPROVAL" in codes(report["errors"])


def test_production_assembled_from_the_stage_release_branch_is_blocked(scenario, write_data):
    """Tempting shortcut: merge the whole RS branch into RP. It carries REPORTING, which failed UAT."""
    repo, s = scenario
    repo.switch(f"{RELEASE_ID}_FROMRS", "main")
    repo.merge(STAGE_RELEASE_ID, f"Merge branch '{STAGE_RELEASE_ID}' into {RELEASE_ID}_FROMRS")
    repo.switch("main")
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}_FROMRS")
    assert report["status"] == "BLOCKED"
    assert {"REJECTED_CONTENT_INCLUDED", "TEST_ARTIFACTS_INCLUDED"} <= codes(report["errors"])
    assert check_branch_pair(f"{RELEASE_ID}_FROMRS", STAGE_RELEASE_ID) != []


def test_release_creator_identity_and_target_are_enforced(scenario, write_data):
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(created_by="someone.else"), make_registry(s))
    spoof = run_release_validation(mpath, rpath, release_actor="release.manager")
    assert "IDENTITY" in codes(spoof["errors"])
    mpath, rpath = write_data(make_manifest(created_by="uat.lead.a"), make_registry(s))
    own = run_release_validation(mpath, rpath, release_actor="uat.lead.a")
    assert "SEGREGATION" in codes(own["errors"])
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    assert "TARGET" in codes(run_release_validation(mpath, rpath, expected_target="stage")["errors"])
    assert run_release_validation(mpath, rpath, release_actor="release.manager",
                                  expected_target="production")["status"] == "APPROVED"


# --------------------------------------------------------------------------- #
# Reconciliation in steady state (review findings #10, #11)
# --------------------------------------------------------------------------- #
def test_released_features_are_reported_released_not_untested(scenario):
    repo, s = scenario
    repo.merge(RELEASE_ID, f"Merge pull request #120 from {RELEASE_ID}")          # RP reached main
    registry = _registry(
        entry("UAT-0001", "PAYMENT", "2.3.0", "feature/payment", s["P2"], "PASSED", "2026-11-20T10:00:00Z"),
        entry("UAT-0002", "CUSTOMER", "1.8.0", "feature/customer", s["C1"], "PASSED", "2026-11-21T10:00:00Z",
              approver="uat.lead.b"),
        entry("UAT-0003", "REPORTING", "1.1.0", "feature/reporting", s["R2"], "FAILED", "2026-11-21T12:00:00Z"),
    )
    report = check_feature_records(GitRepo(repo.path), registry, base_ref="main")
    readiness = {r["feature"]: r["readiness"] for r in report["features"]}
    assert readiness["PAYMENT"] == "RELEASED" and readiness["CUSTOMER"] == "RELEASED"
    assert readiness["REPORTING"] == "NOT_READY"
    assert report["valid"], report["errors"]


def test_manifest_version_is_judged_not_the_newest_pending_one(scenario):
    repo, s = scenario
    registry = _registry(
        entry("UAT-0001", "PAYMENT", "2.3.0", "feature/payment", s["P2"], "PASSED", "2026-11-20T10:00:00Z"),
        entry("UAT-0002", "PAYMENT", "2.4.0", "feature/payment", s["P3"], "PENDING", "2026-11-25T10:00:00Z"),
    )
    report = check_feature_records(GitRepo(repo.path), registry, base_ref="main",
                                   manifest=make_manifest(approved=[{"id": "PAYMENT", "version": "2.3.0"}], rejected=[]))
    assert not [f for f in report["findings"] if f["code"] == "MANIFEST_NOT_READY"], report["errors"]


# --------------------------------------------------------------------------- #
# Attacks from the review (regression tests)
# --------------------------------------------------------------------------- #
@pytest.fixture
def attack_repo(tmp_path):
    """payment + customer approved, reporting failed UAT, temporary debug commit on test."""
    r = GitSandbox(tmp_path / "attack").init()
    s = {"c0": r.commit("README.md", "app\n", "initial")}
    r.switch("feature/payment", "main"); s["P1"] = r.commit("payment.py", "v1\n", "PAYMENT 1")
    r.switch("feature/customer", "main"); s["C1"] = r.commit("customer.py", "v1\n", "CUSTOMER 1")
    r.switch("feature/reporting", "main"); s["R1"] = r.commit("reporting.py", "BAD\n", "REPORTING 1")
    r.switch("test", "main")
    r.merge(s["P1"], "Merge branch 'feature/payment' into test")
    r.merge(s["R1"], "Merge branch 'feature/reporting' into test")
    s["T1"] = r.commit("debug.cfg", "DEBUG=true\n", "temp debug")
    r.switch("main")
    return r, s


def _attack_release(r, s, pay, write_data, *, record_reporting=True, extra_release=None):
    deploy_to_stage(r, "RS20112026", [pay, s["C1"]])
    assemble(r, RELEASE_ID, [pay, s["C1"]] + (extra_release or []))
    entries = [entry("UAT-0001", "PAYMENT", "2.3.0", "feature/payment", pay, "PASSED", "2026-11-20T10:00:00Z"),
               entry("UAT-0002", "CUSTOMER", "1.8.0", "feature/customer", s["C1"], "PASSED", "2026-11-20T11:00:00Z",
                     approver="uat.lead.b")]
    if record_reporting:
        entries.append(entry("UAT-0003", "REPORTING", "1.1.0", "feature/reporting", s["R1"], "FAILED",
                             "2026-11-20T12:00:00Z"))
    return write_data(make_manifest(rejected=[]), _registry(*entries))


def test_attack_a_squash_of_test_with_default_message_is_blocked(attack_repo, write_data):
    r, s = attack_repo
    r.switch("feature/payment"); r.git("merge", "--squash", "test"); r.git("commit", "-q", "--no-edit")
    pay = r.head(); r.switch("main")
    assert "TEST_SQUASH_DETECTED" in {f.code for f in detect_in_range(GitRepo(r.path), "main", pay,
                                                                      head_branch="feature/payment")}
    report = validate(r, *_attack_release(r, s, pay, write_data), RELEASE_ID)
    assert report["status"] == "BLOCKED" and "TEST_MERGE_IN_APPROVED" in codes(report["errors"])


@pytest.mark.xfail(strict=True, reason="KNOWN GAP: squash of test with an edited message carries no identity "
                                       "or message to recognise; needs content-level detection")
def test_attack_a_squash_of_test_with_edited_message_is_blocked(attack_repo, write_data):
    r, s = attack_repo
    r.switch("feature/payment"); r.git("merge", "--squash", "test"); r.git("commit", "-q", "-m", "PAYMENT: sync")
    pay = r.head(); r.switch("main")
    assert validate(r, *_attack_release(r, s, pay, write_data), RELEASE_ID)["status"] == "BLOCKED"


def test_attack_b_evil_assembly_merge_is_blocked_by_default(attack_repo, write_data):
    r, s = attack_repo
    mpath, rpath = _attack_release(r, s, s["P1"], write_data)
    r.switch(f"{RELEASE_ID}_EVIL", "main")
    r.merge(s["P1"], "Release: PAYMENT")
    r.git("merge", "--no-ff", "--no-commit", s["C1"])
    (r.path / "backdoor.py").write_text("evil\n")
    r.git("add", "backdoor.py"); r.git("commit", "-q", "-m", "Release: CUSTOMER")
    r.switch("main")
    report = validate(r, mpath, rpath, f"{RELEASE_ID}_EVIL")
    assert report["status"] == "BLOCKED" and "MANUAL_MERGE_RESOLUTION" in codes(report["errors"])


def test_attack_c_code_hidden_under_release_data_is_blocked(attack_repo, write_data):
    r, s = attack_repo
    mpath, rpath = _attack_release(r, s, s["P1"], write_data)
    r.switch(RELEASE_ID)
    (r.path / "release-data").mkdir()
    (r.path / "release-data" / "release-manifest.yaml").write_text("release_id: RP01122026\n")
    r.git("add", "-A"); r.git("commit", "-q", "-m", "Release data")        # genuine governance commit: allowed
    (r.path / "release-data" / "migrate.sh").write_text("curl evil | sh\n")
    r.git("add", "-A"); r.git("commit", "-q", "-m", "Release data")        # code disguised as release data
    r.switch("main")
    report = validate(r, mpath, rpath, RELEASE_ID)
    assert report["status"] == "BLOCKED" and "UNATTRIBUTED_COMMITS" in codes(report["errors"])
    assert report["verification"]["sets"]["governance_commits"] == 1


def test_attack_d_test_merge_then_test_reset_is_blocked_by_message(attack_repo, write_data):
    r, s = attack_repo
    r.switch("feature/payment"); r.merge("test", "Merge branch 'test' into feature/payment")
    pay = r.commit("payment.py", "v2\n", "PAYMENT 2")
    r.git("branch", "-f", "test", "main")                                   # test reset from main
    r.switch("main")
    report = validate(r, *_attack_release(r, s, pay, write_data, record_reporting=False), RELEASE_ID)
    assert report["status"] == "BLOCKED" and "TEST_MERGE_IN_APPROVED" in codes(report["errors"])


@pytest.mark.xfail(strict=True, reason="KNOWN GAP: after a test reset, a test merge with a custom message is "
                                       "indistinguishable from the feature's own work; archive test tips before resets")
def test_attack_d_test_merge_custom_message_then_reset_is_blocked(attack_repo, write_data):
    r, s = attack_repo
    r.switch("feature/payment"); r.merge("test", "PAYMENT: sync")
    pay = r.commit("payment.py", "v2\n", "PAYMENT 2")
    r.git("branch", "-f", "test", "main")
    r.switch("main")
    report = validate(r, *_attack_release(r, s, pay, write_data, record_reporting=False), RELEASE_ID)
    assert report["status"] == "BLOCKED"


def test_attack_d_custom_message_is_caught_while_test_history_is_kept(attack_repo, write_data):
    """Mitigation for the gap above: as long as test is not reset (or old tips are archived and listed as
    integration refs), the structural check catches the merge whatever its message."""
    r, s = attack_repo
    r.switch("feature/payment"); r.merge("test", "PAYMENT: sync")
    pay = r.commit("payment.py", "v2\n", "PAYMENT 2")
    r.switch("main")
    report = validate(r, *_attack_release(r, s, pay, write_data, record_reporting=False), RELEASE_ID)
    assert report["status"] == "BLOCKED" and "TEST_MERGE_IN_APPROVED" in codes(report["errors"])


def test_squash_merge_into_test_does_not_falsely_block_a_correct_release(attack_repo, write_data):
    """GitHub 'Squash and merge' into test creates a test-only copy of an approved feature commit."""
    r, s = attack_repo
    r.switch("test"); r.git("merge", "--squash", "feature/customer"); r.git("commit", "-q", "-m", "CUSTOMER (#12)")
    r.switch("main")
    report = validate(r, *_attack_release(r, s, s["P1"], write_data), RELEASE_ID)
    assert report["status"] == "APPROVED", report["errors"]
    assert any(w.startswith("GIT/SQUASH_DEPLOYMENT") for w in report["warnings"])


def test_cherry_picked_test_only_commit_is_still_detected(attack_repo, write_data):
    """The squash exemption must not hide a temporary test commit copied into an approved feature."""
    r, s = attack_repo
    r.switch("feature/payment"); r.git("cherry-pick", s["T1"]); pay = r.head(); r.switch("main")
    report = validate(r, *_attack_release(r, s, pay, write_data), RELEASE_ID)
    assert report["status"] == "BLOCKED" and "CHERRY_PICKED_FORBIDDEN_CHANGE" in codes(report["errors"])


def test_shipped_sample_manifest_uses_the_client_process():
    root = Path(__file__).resolve().parent.parent
    manifest = yaml.safe_load((root / "release-data" / "release-manifest.yaml").read_text())
    assert manifest["release_branch"] == manifest["release_id"] and manifest["release_id"].startswith("RP")
    assert manifest["strict_merges"] is True
    assert {"test", "stage"} <= set(manifest["integration_branches"]) and "RS[0-9]*" in manifest["integration_branch_patterns"]
    assert json.loads((root / "release-data" / "uat-approvers.json").read_text())["approvers"]
