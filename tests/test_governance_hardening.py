"""Controls added after the technical review.

Covers: multi-team release selection (approved / failed / pending / not selected), shared Test without
disruption, approver allow-list, back-dated decisions, registry pinning, timestamp handling, repeated and
interrupted runs, two-repository record reconciliation, and repository-configuration guards.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import RELEASE_ID, GitSandbox, make_manifest, make_registry

from check_feature_records import check_feature_records
from create_audit_report import read_event_file
from detect_test_merge import detect_in_range
from governance_common import AuditError, AuditLogger, GitRepo, sha256_file, write_json
from validate_release import run_release_validation
from validate_uat_registry import validate_registry_data, load_and_validate_registry

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"


def codes(errors):
    return {e.split(":")[0].split("/")[-1] for e in errors}


def entry(eid, fid, version, branch, sha, status, ts, approver="uat.lead.a", **extra):
    e = {"entry_id": eid, "feature_id": fid, "version": version, "branch": branch, "commit_sha": sha,
         "status": status, "approver": {"id": approver, "name": "UAT Lead", "role": "UAT Lead"},
         "timestamp": ts, "environment": "uat", "pull_requests": [200], "work_items": ["WI-1"],
         "evidence": [{"type": "test-report", "uri": f"https://evidence.example.com/{eid}", "sha256": "0" * 64}]}
    if status in ("FAILED", "REVOKED"):
        e["comments"] = "not accepted"
    if status == "PENDING":
        e["evidence"] = []
    e.update(extra)
    return e


APPROVERS = {"approvers": [
    {"id": "uat.lead.a", "name": "Lead A", "features": ["PAYMENT", "REPORTING"]},
    {"id": "uat.lead.b", "name": "Lead B", "features": ["CUSTOMER"]},
    {"id": "uat.lead.c", "name": "Lead C", "features": ["INVENTORY", "SEARCH"]},
    {"id": "uat.lead.gone", "name": "Former lead", "features": ["*"], "active": False},
]}


@pytest.fixture
def approvers_file(tmp_path):
    path = tmp_path / "uat-approvers.json"
    path.write_text(json.dumps(APPROVERS), encoding="utf-8")
    return path


@pytest.fixture
def multi_team(scenario):
    """Scenario A plus two more teams.

    feature/inventory (team B): deployed to Test and to Stage (RS-2026-11-23), UAT PENDING
    feature/search    (team C): never deployed to Test
    RP-...-PENDING            : correct release + the pending INVENTORY commit (must be blocked)
    """
    repo, s = scenario
    repo.switch("feature/inventory", "main")
    s["I1"] = repo.commit("inventory.py", "v1\n", "INVENTORY: stock levels")
    repo.switch("test")
    s["Mi"] = repo.merge(s["I1"], "Merge branch 'feature/inventory' into test")
    # INVENTORY is selected for the next Stage release: deployed to Stage, UAT still running.
    repo.switch("RS-2026-11-23", "main")
    repo.merge(s["I1"], "Stage release: merge INVENTORY 0.9.0")
    repo.switch("stage")
    repo.merge("RS-2026-11-23", "Merge branch 'RS-2026-11-23' into stage")
    repo.switch("feature/search", "main")
    s["S1"] = repo.commit("search.py", "v1\n", "SEARCH: full-text search")
    repo.switch(f"{RELEASE_ID}-PENDING", "main")
    repo.merge(s["P2"], "Release: merge PAYMENT 2.3.0")
    repo.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    repo.merge(s["I1"], "Release: merge INVENTORY (UAT still pending)")
    repo.switch(f"{RELEASE_ID}-UNSELECTED", "main")
    repo.merge(s["P2"], "Release: merge PAYMENT 2.3.0")
    repo.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    repo.merge(s["S1"], "Release: merge SEARCH (approved, not selected)")
    repo.switch("main")
    return repo, s


def multi_registry(s):
    return make_registry(s, extra=[
        entry("UAT-0010", "INVENTORY", "0.9.0", "feature/inventory", s["I1"], "PENDING",
              "2026-11-23T10:00:00Z", approver="uat.lead.c"),
        entry("UAT-0011", "SEARCH", "1.0.0", "feature/search", s["S1"], "PASSED",
              "2026-11-23T11:00:00Z", approver="uat.lead.c"),
    ])


def validate(repo, mpath, rpath, ref, **kw):
    return run_release_validation(mpath, rpath, verify_git=True, repo_path=repo.path,
                                  base_ref="main", release_ref=ref, **kw)


# --------------------------------------------------------------------------- #
# Multi-team selection: exactly which changes enter the Production release
# --------------------------------------------------------------------------- #
def test_multi_team_release_contains_exactly_the_approved_features(multi_team, write_data):
    repo, s = multi_team
    mpath, rpath = write_data(make_manifest(), multi_registry(s))
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}")
    assert report["status"] == "APPROVED", report["errors"]
    decisions = {d["feature"]: (d["decision"], d["reasons"]) for d in report["features"]}
    assert decisions == {
        "PAYMENT": ("APPROVED", []),
        "CUSTOMER": ("APPROVED", []),
        "REPORTING": ("EXCLUDED", ["MANIFEST_REJECTED"]),
        "INVENTORY": ("EXCLUDED", ["UAT_PENDING"]),
        "SEARCH": ("EXCLUDED", ["NOT_SELECTED"]),
    }
    release = set(GitRepo(repo.path).rev_list([f"{RELEASE_ID}"], ["main"]))
    assert {s["P1"], s["P2"], s["C1"]} <= release
    assert not release & {s["R1"], s["R2"], s["I1"], s["S1"], s["T1"], s["M_bad"], s["P3"]}
    assert report["verification"]["proof"]["holds"] is True


def test_pending_uat_feature_in_release_is_blocked(multi_team, write_data):
    repo, s = multi_team
    mpath, rpath = write_data(make_manifest(), multi_registry(s))
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}-PENDING")
    assert report["status"] == "BLOCKED"
    assert "REJECTED_CONTENT_INCLUDED" in codes(report["errors"])
    leaked = report["verification"]["findings"]["rejected_included"]
    assert [c["sha"] for c in leaked["INVENTORY"]] == [s["I1"]]


def test_pending_feature_approved_in_manifest_is_blocked(multi_team, write_data):
    repo, s = multi_team
    approved = [{"id": "PAYMENT", "version": "2.3.0"}, {"id": "INVENTORY", "version": "0.9.0"}]
    mpath, rpath = write_data(make_manifest(approved=approved), multi_registry(s))
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}-PENDING")
    assert report["status"] == "BLOCKED"
    assert "MISSING_UAT" in codes(report["errors"])


def test_approved_but_unselected_feature_cannot_ride_along(multi_team, write_data):
    repo, s = multi_team
    mpath, rpath = write_data(make_manifest(), multi_registry(s))
    report = validate(repo, mpath, rpath, f"{RELEASE_ID}-UNSELECTED")
    assert report["status"] == "BLOCKED"
    assert "UNATTRIBUTED_COMMITS" in codes(report["errors"])
    unknown = {c["sha"] for c in report["verification"]["findings"]["unattributed_commits"]}
    assert s["S1"] in unknown


def test_shared_test_does_not_disrupt_features_that_never_merged_it(multi_team):
    """Teams keep deploying to Test; only a branch that imports Test content is flagged."""
    repo, s = multi_team
    git = GitRepo(repo.path)
    for branch in ("feature/customer", "feature/inventory", "feature/search", "feature/reporting"):
        assert detect_in_range(git, "main", branch, head_branch=branch) == [], branch
    flagged = {f.code for f in detect_in_range(git, "main", "feature/payment", head_branch="feature/payment")}
    assert "TEST_MERGE_DETECTED" in flagged


# --------------------------------------------------------------------------- #
# UAT approvals: allow-list, back-dating, timestamps
# --------------------------------------------------------------------------- #
def _registry(*entries):
    return {"schema_version": "1.0", "registry_id": "REG-TEST", "updated_at": "2026-11-30T00:00:00Z", "entries": list(entries)}


SHA_A, SHA_B = "a" * 40, "b" * 40


def test_new_decision_needs_allow_listed_authorised_active_approver(tmp_path, approvers_file):
    base = _registry(entry("UAT-0001", "PAYMENT", "1.0.0", "feature/payment", SHA_A, "PASSED", "2026-11-01T00:00:00Z"))
    cases = {
        "uat.lead.a": None,                                   # authorised
        "someone.else": "not in the UAT approver allow-list",
        "uat.lead.b": "not authorised for feature PAYMENT",
        "uat.lead.gone": "inactive",
    }
    baseline = tmp_path / "base.json"
    baseline.write_text(json.dumps(base))
    for approver, expected in cases.items():
        new = entry("UAT-0002", "PAYMENT", "1.1.0", "feature/payment", SHA_B, "PASSED", "2026-11-02T00:00:00Z",
                    approver=approver)
        current = tmp_path / f"{approver}.json"
        current.write_text(json.dumps(_registry(base["entries"][0], new)))
        result, _ = load_and_validate_registry(current, baseline_path=baseline, approvers_path=approvers_file)
        if expected is None:
            assert result.valid, result.errors
        else:
            assert any(e.startswith("APPROVER:") and expected in e for e in result.errors), (approver, result.errors)


def test_pending_entry_is_exempt_and_old_entries_are_not_rechecked(tmp_path, approvers_file):
    old = entry("UAT-0001", "PAYMENT", "1.0.0", "feature/payment", SHA_A, "PASSED", "2026-11-01T00:00:00Z",
                approver="uat.lead.gone")                    # recorded while the lead was still active
    pending = entry("UAT-0002", "SEARCH", "1.0.0", "feature/search", SHA_B, "PENDING", "2026-11-02T00:00:00Z",
                    approver="anyone.at.all")
    baseline = tmp_path / "base.json"
    baseline.write_text(json.dumps(_registry(old)))
    current = tmp_path / "cur.json"
    current.write_text(json.dumps(_registry(old, pending)))
    result, _ = load_and_validate_registry(current, baseline_path=baseline, approvers_path=approvers_file)
    assert result.valid, result.errors


def test_missing_or_corrupt_allow_list_fails_closed(tmp_path):
    current = tmp_path / "cur.json"
    current.write_text(json.dumps(_registry(entry("UAT-0001", "PAYMENT", "1.0.0", "feature/payment", SHA_A,
                                                  "PASSED", "2026-11-01T00:00:00Z"))))
    result, _ = load_and_validate_registry(current, approvers_path=tmp_path / "missing.json")
    assert any(e.startswith("LOAD:") for e in result.errors)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"approvers": [{"id": "x.y"}]}))
    result, _ = load_and_validate_registry(current, approvers_path=bad)
    assert any(e.startswith("APPROVERS:") for e in result.errors)


def test_release_blocks_on_unauthorised_approver(scenario, write_data, approvers_file):
    repo, s = scenario
    registry = make_registry(s)
    registry["entries"][1]["approver"]["id"] = "uat.lead.a"   # lead A is not authorised for CUSTOMER
    mpath, rpath = write_data(make_manifest(), registry)
    report = run_release_validation(mpath, rpath, approvers_path=approvers_file)
    assert report["status"] == "BLOCKED"
    assert any(e.startswith("APPROVER:") and "CUSTOMER" in e for e in report["errors"])
    ok = run_release_validation(*write_data(make_manifest(), make_registry(s)), approvers_path=approvers_file)
    assert ok["status"] == "APPROVED", ok["errors"]


def test_back_dated_decision_is_rejected_per_feature():
    passed = entry("UAT-0001", "PAYMENT", "2.3.0", "feature/payment", SHA_A, "PASSED", "2026-11-20T10:00:00Z")
    other = entry("UAT-0002", "CUSTOMER", "1.0.0", "feature/customer", SHA_B, "PASSED", "2026-11-25T10:00:00Z",
                  approver="uat.lead.b")
    baseline = _registry(passed, other)
    # A revocation back-dated before the PASSED it should override would be silently ignored.
    revoke = entry("UAT-0003", "PAYMENT", "2.3.0", "feature/payment", SHA_A, "REVOKED", "2026-11-19T10:00:00Z")
    result = validate_registry_data(_registry(passed, other, revoke), baseline=baseline)
    assert any(e.startswith("HISTORY:") and "back-dated" in e for e in result.errors)
    # Parallel release branches: an entry older than ANOTHER feature's latest decision is fine.
    parallel = entry("UAT-0004", "SEARCH", "1.0.0", "feature/search", "c" * 40, "PASSED", "2026-11-21T10:00:00Z")
    result = validate_registry_data(_registry(passed, other, parallel), baseline=baseline)
    assert not [e for e in result.errors if e.startswith("HISTORY:")], result.errors


def test_newer_failure_compares_real_time_not_strings(scenario, write_data):
    repo, s = scenario
    older_failure = entry("UAT-0020", "PAYMENT", "2.4.0", "feature/payment", s["P3"], "FAILED",
                          "2026-11-20T11:30:00+02:00")       # 09:30Z: BEFORE the 10:00Z approval
    mpath, rpath = write_data(make_manifest(), make_registry(s, extra=[older_failure]))
    assert not any(w.startswith("NEWER_FAILURE") for w in run_release_validation(mpath, rpath)["warnings"])
    newer_failure = dict(older_failure, timestamp="2026-11-20T13:30:00+02:00")   # 11:30Z: after
    mpath, rpath = write_data(make_manifest(), make_registry(s, extra=[newer_failure]))
    assert any(w.startswith("NEWER_FAILURE") for w in run_release_validation(mpath, rpath)["warnings"])


# --------------------------------------------------------------------------- #
# Registry pin
# --------------------------------------------------------------------------- #
def test_registry_pin_required_matched_and_skippable(scenario, write_data):
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    missing = run_release_validation(mpath, rpath, require_registry_pin=True)
    assert any(e.startswith("INTEGRITY:") and "no uat_registry_sha256" in e for e in missing["errors"])

    pinned = make_manifest(uat_registry_sha256=sha256_file(rpath))
    mpath, rpath = write_data(pinned, make_registry(s))
    assert run_release_validation(mpath, rpath, require_registry_pin=True)["status"] == "APPROVED"

    changed = make_registry(s)
    changed["updated_at"] = "2026-11-26T00:00:00Z"            # any change after pinning
    mpath, rpath = write_data(pinned, changed)
    report = run_release_validation(mpath, rpath, require_registry_pin=True)
    assert any(e.startswith("INTEGRITY:") and "does not match" in e for e in report["errors"])
    skipped = run_release_validation(mpath, rpath, skip_registry_pin=True)
    assert skipped["status"] == "APPROVED"
    assert any(w.startswith("INTEGRITY:") for w in skipped["warnings"])


def test_revocation_after_gate_blocks_pre_deploy_revalidation(scenario, write_data):
    """Gate passed, then UAT revoked PAYMENT while the deployment waited for approval."""
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    assert run_release_validation(mpath, rpath)["status"] == "APPROVED"
    revoke = entry("UAT-0030", "PAYMENT", "2.3.0", "feature/payment", s["P2"], "REVOKED", "2026-11-29T10:00:00Z")
    mpath, rpath = write_data(make_manifest(), make_registry(s, extra=[revoke]))
    report = run_release_validation(mpath, rpath, skip_registry_pin=True)
    assert report["status"] == "BLOCKED" and "FAILED_UAT" in codes(report["errors"])


# --------------------------------------------------------------------------- #
# Repeated and interrupted runs
# --------------------------------------------------------------------------- #
def test_repeated_runs_give_identical_verdicts_and_a_valid_audit_chain(scenario, write_data, tmp_path):
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    log = tmp_path / "audit" / "gate.jsonl"
    verdicts = []
    for _ in range(3):
        for ref in (f"{RELEASE_ID}", f"{RELEASE_ID}-BAD"):
            r = validate(repo, mpath, rpath, ref, audit=AuditLogger(log, required=True))
            verdicts.append((ref, r["status"], r["verification"]["proof"]["release_digest"],
                             r["verification"]["proof"]["expected_digest"], tuple(sorted(r["errors"]))))
    assert verdicts[0:2] == verdicts[2:4] == verdicts[4:6]
    assert verdicts[0][1] == "APPROVED" and verdicts[1][1] == "BLOCKED"
    events, problems = read_event_file(log)
    assert problems == [] and [e["sequence"] for e in events] == list(range(1, len(events) + 1))


def test_interrupted_audit_write_blocks_the_next_mandatory_run(scenario, write_data, tmp_path):
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    log = tmp_path / "gate.jsonl"
    AuditLogger(log, required=True).log("RELEASE_VALIDATION_STARTED", "INFO")
    with log.open("a", encoding="utf-8") as handle:
        handle.write('{"sequence": 2, "timestamp": "2026-')     # runner killed mid-write
    with pytest.raises(AuditError):
        AuditLogger(log, required=True)
    proc = subprocess.run([sys.executable, str(SCRIPTS / "validate_release.py"), "--manifest", str(mpath),
                           "--registry", str(rpath), "--audit-file", str(log), "--audit-required"],
                          capture_output=True, text=True)
    assert proc.returncode == 3, proc.stdout + proc.stderr
    _, problems = read_event_file(log)
    assert any("possible partial write" in p for p in problems)


def test_interrupted_report_write_never_leaves_a_half_written_report(tmp_path, monkeypatch):
    target = tmp_path / "report.json"
    write_json(target, {"status": "BLOCKED"})

    def crash(*_args, **_kwargs):
        raise OSError("runner lost")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError):
        write_json(target, {"status": "APPROVED", "big": "x" * 10000})
    assert json.loads(target.read_text()) == {"status": "BLOCKED"}


# --------------------------------------------------------------------------- #
# Two repositories: developer records -> release owner
# --------------------------------------------------------------------------- #
@pytest.fixture
def governance_repo(tmp_path):
    """A SEPARATE repository holding the release owner's records."""
    gov = GitSandbox(tmp_path / "governance").init()
    gov.commit("README.md", "governance data\n", "init")
    return gov


def publish(gov: GitSandbox, registry: dict) -> Path:
    path = gov.path / "release-data" / "uat-registry.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(registry, indent=2), encoding="utf-8")
    gov.git("add", "-A")
    gov.git("commit", "-q", "-m", "UAT decisions")
    return path


def test_two_repo_reconciliation_reports_missing_and_incomplete_records(multi_team, governance_repo, tmp_path):
    repo, s = multi_team
    customer_incomplete = entry("UAT-0002", "CUSTOMER", "1.8.0", "feature/customer", s["C1"], "PASSED",
                                "2026-11-21T10:00:00Z", approver="uat.lead.b")
    del customer_incomplete["work_items"]
    registry = _registry(
        entry("UAT-0001", "PAYMENT", "2.3.0", "feature/payment", s["P2"], "PASSED", "2026-11-20T10:00:00Z"),
        customer_incomplete,
        entry("UAT-0003", "REPORTING", "1.1.0", "feature/reporting", s["R2"], "FAILED", "2026-11-22T10:00:00Z"),
        entry("UAT-0004", "SEARCH", "1.0.0", "feature/search", s["S1"], "PASSED", "2026-11-23T10:00:00Z",
              approver="uat.lead.c"),
        entry("UAT-0005", "GHOST", "1.0.0", "feature/ghost", "d" * 40, "PASSED", "2026-11-23T11:00:00Z"),
        # no record at all for feature/inventory, although it is deployed to Stage for UAT
    )
    path = publish(governance_repo, registry)
    report = check_feature_records(GitRepo(repo.path), json.loads(path.read_text()), base_ref="main",
                                   manifest=make_manifest())
    rows = {r["feature"]: r for r in report["features"]}
    assert rows["PAYMENT"]["readiness"] == "READY"
    assert rows["CUSTOMER"]["readiness"] == "NOT_READY" and "INCOMPLETE_RECORD" in rows["CUSTOMER"]["reasons"]
    assert rows["REPORTING"]["readiness"] == "NOT_READY"
    assert "UNTESTED_APPROVAL" in rows["SEARCH"]["reasons"]
    assert "ORPHAN_RECORD" in rows["GHOST"]["reasons"]
    assert report["unrecorded_stage_branches"] == ["feature/inventory"]
    found = {f["code"] for f in report["findings"]}
    assert {"MISSING_RECORD", "INCOMPLETE_RECORD", "ORPHAN_RECORD", "UNTESTED_APPROVAL",
            "POST_APPROVAL_CHANGES", "MANIFEST_NOT_READY"} <= found
    assert not report["valid"]

    # The same check from the command line, exactly as the release owner runs it.
    out = tmp_path / "records.json"
    proc = subprocess.run([sys.executable, str(SCRIPTS / "check_feature_records.py"), "--repo", str(repo.path),
                           "--registry", str(path), "--base-ref", "main", "--output", str(out),
                           "--audit-file", str(tmp_path / "records.jsonl"), "--audit-required"],
                          capture_output=True, text=True)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "feature/inventory" in proc.stdout and json.loads(out.read_text())["valid"] is False


def test_branch_cut_from_a_recorded_branch_is_not_a_missing_record(scenario, governance_repo):
    """feature/payment-v2 starts from feature/payment: it shares PAYMENT's deployed commit, which is recorded."""
    repo, s = scenario
    repo.git("branch", "feature/payment-v2", s["P2"])
    registry = _registry(
        entry("UAT-0001", "PAYMENT", "2.3.0", "feature/payment", s["P2"], "PASSED", "2026-11-20T10:00:00Z"),
        entry("UAT-0002", "CUSTOMER", "1.8.0", "feature/customer", s["C1"], "PASSED", "2026-11-21T10:00:00Z",
              approver="uat.lead.b"),
        entry("UAT-0003", "REPORTING", "1.1.0", "feature/reporting", s["R2"], "FAILED", "2026-11-22T10:00:00Z"),
    )
    path = publish(governance_repo, registry)
    report = check_feature_records(GitRepo(repo.path), json.loads(path.read_text()), base_ref="main")
    assert report["unrecorded_stage_branches"] == []
    assert not [f for f in report["findings"] if f["code"] == "MISSING_RECORD"]


def test_two_repo_reconciliation_detects_contaminated_and_rewritten_approvals(scenario, governance_repo):
    repo, s = scenario
    repo.switch("feature/rebased", "main")
    x1 = repo.commit("rebased.py", "v1\n", "REBASED: first version")
    repo.switch("test")
    repo.merge(x1, "Merge branch 'feature/rebased' into test")
    repo.git("branch", "-f", "feature/rebased", "main")          # history rewritten after approval
    repo.switch("feature/rebased")
    repo.commit("rebased.py", "v1b\n", "REBASED: first version (rebased)")
    repo.switch("main")
    registry = _registry(
        entry("UAT-0001", "PAYMENT", "2.4.0", "feature/payment", s["P3"], "PASSED", "2026-11-26T10:00:00Z"),
        entry("UAT-0002", "REBASED", "1.0.0", "feature/rebased", x1, "PASSED", "2026-11-26T11:00:00Z"),
    )
    path = publish(governance_repo, registry)
    report = check_feature_records(GitRepo(repo.path), json.loads(path.read_text()), base_ref="main")
    rows = {r["feature"]: r for r in report["features"]}
    assert "CONTAMINATED_APPROVAL" in rows["PAYMENT"]["reasons"]
    assert "REWRITTEN_HISTORY" in rows["REBASED"]["reasons"]


def test_complete_records_are_ready(scenario, governance_repo):
    repo, s = scenario
    registry = _registry(
        entry("UAT-0001", "PAYMENT", "2.3.0", "feature/payment", s["P2"], "PASSED", "2026-11-20T10:00:00Z"),
        entry("UAT-0002", "CUSTOMER", "1.8.0", "feature/customer", s["C1"], "PASSED", "2026-11-21T10:00:00Z",
              approver="uat.lead.b"),
        entry("UAT-0003", "REPORTING", "1.1.0", "feature/reporting", s["R2"], "FAILED", "2026-11-22T10:00:00Z"),
    )
    path = publish(governance_repo, registry)
    report = check_feature_records(GitRepo(repo.path), json.loads(path.read_text()), base_ref="main",
                                   manifest=make_manifest())
    assert report["valid"], report["errors"]
    assert {r["feature"]: r["readiness"] for r in report["features"]} == {
        "PAYMENT": "READY", "CUSTOMER": "READY", "REPORTING": "NOT_READY"}


# --------------------------------------------------------------------------- #
# Repository configuration guards (the class of defect found in review)
# --------------------------------------------------------------------------- #
def test_every_codeowners_path_exists():
    missing = []
    for line in (ROOT / ".github" / "CODEOWNERS").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        pattern = line.split()[0]
        if pattern == "*":
            continue
        if not (ROOT / pattern.lstrip("/")).exists():
            missing.append(pattern)
    assert missing == [], f"CODEOWNERS protects paths that do not exist: {missing}"


def test_docs_point_to_the_real_hooks_directory():
    assert (ROOT / ".githooks" / "pre-push").exists()
    stale = [str(p.relative_to(ROOT)) for p in [*ROOT.glob("*.md"), *ROOT.glob("docs/*.md"), *ROOT.glob(".githooks/*")]
             if re.search(r"core\.hooksPath hooks\b", p.read_text(encoding="utf-8"))]
    assert stale == []


def test_hooks_are_executable():
    """Git silently ignores a hook without the executable bit ("hint: ... ignored"): the hook then never runs."""
    from check_hooks import MANAGED_HOOKS
    for name in MANAGED_HOOKS:          # _hook_audit.sh is sourced and hooks.lock.json is data: not executed
        assert os.access(ROOT / ".githooks" / name, os.X_OK), f"{name} is not executable (git update-index --chmod=+x)"


def test_shipped_sample_data_passes_strict_production_options():
    proc = subprocess.run([sys.executable, str(SCRIPTS / "validate_release.py"), "--require-registry-pin",
                           "--approvers", str(ROOT / "release-data" / "uat-approvers.json")],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
