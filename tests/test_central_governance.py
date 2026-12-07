"""Task 3 - Central Governance Layer: release manifest, UAT registry and release validation engine.

Every control here runs in GitHub Actions from trusted tooling and works with NO hooks installed.
"""
from __future__ import annotations

import copy
import subprocess
import sys

import pytest

from conftest import RELEASE_ID, SCRIPTS, make_manifest, make_registry

from validate_manifest import validate_manifest_data
from validate_release import run_release_validation
from validate_uat_registry import validate_registry_data


def codes(messages):
    return {m.split(":")[0].split("/")[-1] for m in messages}


APPROVAL = {
    "PAYMENT": {"uat_entry_id": "UAT-0001", "approved_by": "uat.lead.a", "approved_at": "2026-11-20T10:00:00Z"},
    "CUSTOMER": {"uat_entry_id": "UAT-0002", "approved_by": "uat.lead.b", "approved_at": "2026-11-21T10:00:00Z"},
}


def manifest_with_approval(changes=None):
    m = make_manifest()
    for feature in m["approved_features"]:
        feature["approval"] = dict(APPROVAL[feature["id"]])
    for (fid, key), value in (changes or {}).items():
        next(f for f in m["approved_features"] if f["id"] == fid)["approval"][key] = value
    return m


# --------------------------------------------------------------------------- #
# Release manifest: release id, approved and rejected features, approval metadata
# --------------------------------------------------------------------------- #
def test_manifest_tracks_release_id_features_and_approval_metadata():
    result, manifest = validate_manifest_data(manifest_with_approval())
    assert result.valid, result.errors
    assert manifest["release_id"] == RELEASE_ID
    assert [f["id"] for f in manifest["approved_features"]] == ["PAYMENT", "CUSTOMER"]
    assert manifest["approved_features"][0]["approval"]["uat_entry_id"] == "UAT-0001"
    assert [f["id"] for f in manifest["rejected_features"]] == ["REPORTING"]


@pytest.mark.parametrize("broken", [{"uat_entry_id": "0001"}, {"approved_by": ""}, {"unexpected": "x"}])
def test_malformed_approval_metadata_is_rejected_by_the_schema(broken):
    m = manifest_with_approval()
    m["approved_features"][0]["approval"].update(broken)
    assert not validate_manifest_data(m)[0].valid


def test_release_without_release_id_or_feature_lists_is_rejected():
    for key in ("release_id", "approved_features", "rejected_features"):
        m = make_manifest()
        del m[key]
        assert not validate_manifest_data(m)[0].valid, key


# --------------------------------------------------------------------------- #
# UAT registry: feature, version, approval status, approver, date, evidence
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("field", ["feature_id", "version", "status", "approver", "timestamp", "evidence"])
def test_registry_entry_requires_each_tracked_field(scenario, field):
    _, s = scenario
    registry = make_registry(s)
    del registry["entries"][0][field]
    assert not validate_registry_data(registry).valid


def test_registry_rejects_an_unknown_status_and_a_passed_decision_without_evidence(scenario):
    _, s = scenario
    registry = make_registry(s)
    registry["entries"][0]["status"] = "LOOKS_GOOD"
    assert not validate_registry_data(registry).valid
    registry = make_registry(s)
    registry["entries"][0]["evidence"] = []
    assert not validate_registry_data(registry).valid


def test_hotfix_and_bugfix_branches_are_valid_feature_branches(scenario):
    _, s = scenario
    registry = make_registry(s)
    registry["entries"][0]["branch"] = "hotfix/INC-42"
    assert validate_registry_data(registry).valid
    m = make_manifest()
    m["approved_features"][0]["branch"] = "bugfix/rounding"
    assert validate_manifest_data(m)[0].valid


# --------------------------------------------------------------------------- #
# Approval metadata is checked against the registry
# --------------------------------------------------------------------------- #
def test_matching_approval_metadata_is_accepted(scenario, write_data):
    _, s = scenario
    mpath, rpath = write_data(manifest_with_approval(), make_registry(s))
    report = run_release_validation(mpath, rpath, require_approval_metadata=True)
    assert report["status"] == "APPROVED", report["errors"]
    assert "APPROVAL_METADATA_MISSING" not in codes(report["warnings"])


@pytest.mark.parametrize("key,value", [("uat_entry_id", "UAT-0099"), ("approved_by", "uat.lead.b"),
                                       ("approved_at", "2026-11-19T10:00:00Z"), ("approved_at", "not-a-date")])
def test_approval_metadata_that_differs_from_the_registry_blocks(scenario, write_data, key, value):
    _, s = scenario
    mpath, rpath = write_data(manifest_with_approval({("PAYMENT", key): value}), make_registry(s))
    report = run_release_validation(mpath, rpath)
    assert report["status"] == "BLOCKED" and "APPROVAL_MISMATCH" in codes(report["errors"])


def test_same_instant_in_another_timezone_is_the_same_approval(scenario, write_data):
    _, s = scenario
    m = manifest_with_approval({("PAYMENT", "approved_at"): "2026-11-20T11:00:00+01:00"})
    mpath, rpath = write_data(m, make_registry(s))
    assert run_release_validation(mpath, rpath)["status"] == "APPROVED"


def test_missing_approval_metadata_warns_and_is_required_by_the_gate(scenario, write_data):
    _, s = scenario
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    lenient = run_release_validation(mpath, rpath)
    assert lenient["status"] == "APPROVED" and "APPROVAL_METADATA_MISSING" in codes(lenient["warnings"])
    strict = run_release_validation(mpath, rpath, require_approval_metadata=True)
    assert strict["status"] == "BLOCKED" and "APPROVAL_METADATA_MISSING" in codes(strict["errors"])


def test_newer_revocation_makes_recorded_approval_metadata_stale(scenario, write_data):
    _, s = scenario
    registry = make_registry(s)
    revoked = copy.deepcopy(registry["entries"][0])
    revoked.update({"entry_id": "UAT-0010", "status": "REVOKED", "timestamp": "2026-11-26T10:00:00Z",
                    "comments": "Security finding SEC-7", "supersedes": "UAT-0001"})
    registry["entries"].append(revoked)
    mpath, rpath = write_data(manifest_with_approval(), registry)
    report = run_release_validation(mpath, rpath)
    assert report["status"] == "BLOCKED"
    assert {"FAILED_UAT", "APPROVAL_MISMATCH"} <= codes(report["errors"])


# --------------------------------------------------------------------------- #
# Release validation engine: the four required verifications
# --------------------------------------------------------------------------- #
def _validate(repo, mpath, rpath, ref):
    return run_release_validation(mpath, rpath, verify_git=True, repo_path=repo.path, base_ref="main", release_ref=ref)


def test_every_released_feature_exists(scenario, write_data):
    repo, s = scenario
    approved = make_manifest()["approved_features"] + [{"id": "SEARCH", "version": "1.0.0"}]
    mpath, rpath = write_data(make_manifest(approved=approved), make_registry(s))
    assert "UNKNOWN_FEATURE" in codes(_validate(repo, mpath, rpath, RELEASE_ID)["errors"])


def test_every_feature_passed_uat(scenario, write_data):
    repo, s = scenario
    approved = make_manifest()["approved_features"] + [{"id": "REPORTING", "version": "1.1.0"}]
    mpath, rpath = write_data(make_manifest(approved=approved, rejected=[]), make_registry(s))
    assert "FAILED_UAT" in codes(_validate(repo, mpath, rpath, RELEASE_ID)["errors"])
    registry = make_registry(s)
    registry["entries"][1]["status"] = "PENDING"
    registry["entries"][1]["evidence"] = []
    mpath, rpath = write_data(make_manifest(), registry)
    assert "MISSING_UAT" in codes(_validate(repo, mpath, rpath, RELEASE_ID)["errors"])


def test_rejected_features_are_excluded(scenario, write_data):
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    report = _validate(repo, mpath, rpath, f"{RELEASE_ID}-BAD")
    assert report["status"] == "BLOCKED" and "REJECTED_CONTENT_INCLUDED" in codes(report["errors"])


def test_no_unidentified_change_is_included(scenario, write_data):
    repo, s = scenario
    repo.switch(f"{RELEASE_ID}-HACK", RELEASE_ID)
    repo.commit("hotpatch.py", "x\n", "quick fix directly on the release branch")
    repo.switch("main")
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    report = _validate(repo, mpath, rpath, f"{RELEASE_ID}-HACK")
    assert report["status"] == "BLOCKED" and "UNATTRIBUTED_COMMITS" in codes(report["errors"])


# --------------------------------------------------------------------------- #
# The whole layer, as CI runs it, with no hooks installed
# --------------------------------------------------------------------------- #
def test_central_layer_runs_end_to_end_with_hooks_disabled(scenario, write_data):
    repo, s = scenario
    repo.git("config", "core.hooksPath", "/dev/null")               # no developer safety net at all
    m = manifest_with_approval()
    mpath, rpath = write_data(m, make_registry(s))

    def cli(script, *args):
        return subprocess.run([sys.executable, str(SCRIPTS / script), *args], cwd=repo.path,
                              capture_output=True, text=True).returncode

    assert cli("validate_manifest.py", "--manifest", str(mpath)) == 0
    assert cli("validate_uat_registry.py", "--registry", str(rpath)) == 0
    common = ["--manifest", str(mpath), "--registry", str(rpath), "--verify-git", "--repo", str(repo.path),
              "--base-ref", "main", "--require-approval-metadata", "--expected-target", "production"]
    assert cli("validate_release.py", *common, "--release-ref", RELEASE_ID) == 0
    assert cli("validate_release.py", *common, "--release-ref", f"{RELEASE_ID}-BAD") == 1
