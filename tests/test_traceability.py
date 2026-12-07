"""Task 6 - Traceability model.

    Production Commit -> Release -> Feature -> PR -> UAT Approval -> Approver

Every commit a release adds to production must have the full chain; reports are generated as JSON, Markdown
and CSV.
"""
from __future__ import annotations

import csv
import json
import subprocess
import sys

from conftest import RELEASE_ID, SCRIPTS, make_manifest, make_registry

from build_traceability import build_traceability, render_csv, render_markdown, write_reports
from governance_common import GitRepo

APPROVERS = {"schema_version": "1.0", "approvers": [
    {"id": "uat.lead.a", "name": "Lead A", "features": ["PAYMENT", "REPORTING"], "active": True},
    {"id": "uat.lead.b", "name": "Lead B", "features": ["CUSTOMER"], "active": True}]}
DEPLOYMENT = {"id": "dep-1", "environment": "production"}


def approvers_file(tmp_path, data=APPROVERS):
    path = tmp_path / "uat-approvers.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def trace(repo, paths, ref, tmp_path, **kw):
    kw.setdefault("base_ref", "main")
    kw.setdefault("pre_deployment", True)
    if "approvers_path" not in kw:
        kw["approvers_path"] = approvers_file(tmp_path)
    return build_traceability(*paths, GitRepo(repo.path), ref, release_ref=RELEASE_ID, **kw)


def by_commit(report):
    return {c["commit"]: c for c in report["commits"]}


def codes(errors):
    return {e.split(":")[0] for e in errors}


# --------------------------------------------------------------------------- #
# Full chain for every production commit
# --------------------------------------------------------------------------- #
def test_every_production_commit_traces_to_release_feature_pr_uat_and_approver(scenario, write_data, tmp_path):
    repo, s = scenario
    report = trace(repo, write_data(make_manifest(), make_registry(s)), RELEASE_ID, tmp_path)
    assert report["valid"], report["errors"]
    rows = by_commit(report)
    assert {rows[s[k]]["class"] for k in ("P1", "P2", "C1")} == {"FEATURE"}
    assert {rows[s[k]]["class"] for k in ("RLm1", "RLm2")} == {"RELEASE_MERGE"}
    p1 = rows[s["P1"]]
    assert p1["release"]["release_id"] == RELEASE_ID
    assert p1["features"] == [{"id": "PAYMENT", "version": "2.3.0", "branch": "feature/payment",
                               "approved_commit": s["P2"], "pull_requests": [101], "uat_entry_id": "UAT-0001",
                               "uat_status": "PASSED", "approved_at": "2026-11-20T10:00:00Z",
                               "approver": "uat.lead.a", "approver_authorised": True, "chain_complete": True}]
    assert rows[s["C1"]]["features"][0]["approver"] == "uat.lead.b"
    assert report["summary"] | {"base_commit": None} == {
        "base_commit": None, "production_commits": 5, "feature": 3, "release_merge": 2, "governance": 0,
        "untraceable": 0, "features": 2, "complete_feature_chains": 2}


def test_after_deployment_the_production_merge_on_main_is_traced(scenario, write_data, tmp_path):
    repo, s = scenario
    repo.switch("main")
    repo.merge(RELEASE_ID, f"Merge pull request #200 from {RELEASE_ID}")
    production = repo.head()
    report = trace(repo, write_data(make_manifest(), make_registry(s)), production, tmp_path,
                   base_ref=None, pre_deployment=False, deployment=DEPLOYMENT)
    assert report["valid"], report["errors"]
    assert report["summary"]["base_commit"] == s["c0"]                 # first parent: main before the release
    assert by_commit(report)[production]["class"] == "RELEASE_MERGE"
    assert report["summary"]["production_commits"] == 6
    assert all(c["deployment"]["id"] == "dep-1" for c in report["chains"])


def test_governance_commit_is_traced_to_the_release(scenario, write_data, tmp_path):
    repo, s = scenario
    repo.switch(f"{RELEASE_ID}-GOV", RELEASE_ID)
    gov = repo.commit("release-data/release-manifest.yaml", "x: 1\n", "release: record manifest")
    repo.switch("main")
    report = trace(repo, write_data(make_manifest(), make_registry(s)), f"{RELEASE_ID}-GOV", tmp_path)
    assert report["valid"] and by_commit(report)[gov]["class"] == "GOVERNANCE"


# --------------------------------------------------------------------------- #
# Broken chains block
# --------------------------------------------------------------------------- #
def test_direct_commit_without_feature_is_untraceable(scenario, write_data, tmp_path):
    repo, s = scenario
    repo.switch(f"{RELEASE_ID}-HACK", RELEASE_ID)
    hack = repo.commit("hotpatch.py", "x\n", "quick fix")
    repo.switch("main")
    report = trace(repo, write_data(make_manifest(), make_registry(s)), f"{RELEASE_ID}-HACK", tmp_path)
    assert not report["valid"] and "UNTRACEABLE_COMMITS" in codes(report["errors"])
    assert by_commit(report)[hack]["class"] == "UNTRACEABLE" and report["summary"]["untraceable"] == 1


def test_contaminated_release_lists_every_foreign_commit_as_untraceable(scenario, write_data, tmp_path):
    repo, s = scenario
    report = trace(repo, write_data(make_manifest(), make_registry(s)), f"{RELEASE_ID}-BAD", tmp_path)
    rows = by_commit(report)
    assert not report["valid"]
    for key in ("R1", "R2", "T1", "P3"):                                 # failed UAT, temp code, post-approval
        assert rows[s[key]]["class"] == "UNTRACEABLE", key
    assert rows[s["P2"]]["class"] == "FEATURE"


def test_unauthorised_approver_breaks_the_chain(scenario, write_data, tmp_path):
    repo, s = scenario
    only_a = {"schema_version": "1.0", "approvers": [APPROVERS["approvers"][0]]}
    report = trace(repo, write_data(make_manifest(), make_registry(s)), RELEASE_ID, tmp_path,
                   approvers_path=approvers_file(tmp_path, only_a))
    customer = next(c for c in report["chains"] if c["feature"]["id"] == "CUSTOMER")
    assert not report["valid"] and "authorised_approver" in customer["missing_links"]
    assert customer["approver"]["authorised"] is False
    assert by_commit(report)[s["C1"]]["complete"] is False


def test_manifest_approval_that_names_another_uat_entry_breaks_the_chain(scenario, write_data, tmp_path):
    repo, s = scenario
    manifest = make_manifest()
    manifest["approved_features"][0]["approval"] = {"uat_entry_id": "UAT-0099", "approved_by": "uat.lead.a",
                                                    "approved_at": "2026-11-20T10:00:00Z"}
    report = trace(repo, write_data(manifest, make_registry(s)), RELEASE_ID, tmp_path)
    payment = next(c for c in report["chains"] if c["feature"]["id"] == "PAYMENT")
    assert "uat_approval_matching_manifest" in payment["missing_links"]


def test_missing_pr_breaks_the_chain(scenario, write_data, tmp_path):
    repo, s = scenario
    manifest, registry = make_manifest(), make_registry(s)
    manifest["approved_features"][1].pop("pull_requests")
    registry["entries"][1]["pull_requests"] = []
    report = trace(repo, write_data(manifest, registry), RELEASE_ID, tmp_path)
    customer = next(c for c in report["chains"] if c["feature"]["id"] == "CUSTOMER")
    assert not report["valid"] and "pull_request" in customer["missing_links"]


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #
def test_reports_are_written_as_json_markdown_and_csv(scenario, write_data, tmp_path):
    repo, s = scenario
    report = trace(repo, write_data(make_manifest(), make_registry(s)), RELEASE_ID, tmp_path)
    paths = write_reports(report, tmp_path / "out")
    assert [p.name for p in paths] == ["traceability.json", "traceability.md", "traceability-commits.csv"]
    md = (tmp_path / "out" / "traceability.md").read_text()
    assert "Status: **COMPLETE**" in md and "## Feature chains" in md and "UAT-0002" in md
    rows = list(csv.DictReader((tmp_path / "out" / "traceability-commits.csv").open()))
    assert len(rows) == 5 and {r["class"] for r in rows} == {"FEATURE", "RELEASE_MERGE"}
    p1 = next(r for r in rows if r["commit"] == s["P1"])
    assert (p1["feature"], p1["pull_requests"], p1["uat_entry_id"], p1["approver"]) == \
        ("PAYMENT", "#101", "UAT-0001", "uat.lead.a")


def test_reports_neutralise_formula_and_table_injection_in_commit_subjects(scenario, write_data, tmp_path):
    repo, s = scenario
    repo.switch(f"{RELEASE_ID}-EVIL", RELEASE_ID)
    repo.commit("release-data/release-manifest.yaml", "x: 1\n", '=HYPERLINK("http://x") | col')
    repo.switch("main")
    report = trace(repo, write_data(make_manifest(), make_registry(s)), f"{RELEASE_ID}-EVIL", tmp_path)
    assert "'=HYPERLINK" in render_csv(report)
    assert "\\| col" in render_markdown(report)


def test_release_manager_traces_a_single_production_commit(scenario, write_data, tmp_path):
    repo, s = scenario
    repo.switch(f"{RELEASE_ID}-HACK", RELEASE_ID)
    hack = repo.commit("hotpatch.py", "x\n", "quick fix")
    repo.switch("main")
    mpath, rpath = write_data(make_manifest(), make_registry(s))

    def lookup(ref, sha):
        return subprocess.run([sys.executable, str(SCRIPTS / "build_traceability.py"), "--manifest", str(mpath),
                               "--registry", str(rpath), "--approvers", str(approvers_file(tmp_path)),
                               "--repo", str(repo.path), "--production-ref", ref, "--release-ref", RELEASE_ID,
                               "--base-ref", "main", "--pre-deployment", "--offline", "--commit", sha],
                              capture_output=True, text=True)

    ok = lookup(RELEASE_ID, s["P1"])
    assert ok.returncode == 0, ok.stderr
    row = json.loads(ok.stdout)
    assert row["features"][0]["id"] == "PAYMENT" and row["features"][0]["approver"] == "uat.lead.a"
    bad = lookup(f"{RELEASE_ID}-HACK", hack)
    assert bad.returncode == 1 and json.loads(bad.stdout)["class"] == "UNTRACEABLE"
