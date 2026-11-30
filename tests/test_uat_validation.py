"""UAT registry validation: schema, corruption, conflicts, append-only history, SoD."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from governance_common import DEFAULT_REGISTRY, load_json_file
from validate_uat_registry import effective_entry, load_and_validate_registry, main, validate_registry_data


def sample() -> dict:
    return load_json_file(DEFAULT_REGISTRY)


def test_sample_registry_is_valid():
    result = validate_registry_data(sample())
    assert result.valid, result.errors


def test_corrupt_registry_json(tmp_path):
    path = tmp_path / "uat-registry.json"
    path.write_text('{"schema_version": "1.0", "entries": [', encoding="utf-8")
    result, data = load_and_validate_registry(path)
    assert data is None and any(e.startswith("LOAD:") for e in result.errors)
    assert main(["--registry", str(path)]) == 2


def test_duplicate_json_keys_rejected(tmp_path):
    path = tmp_path / "uat-registry.json"
    path.write_text('{"schema_version": "1.0", "schema_version": "2.0"}', encoding="utf-8")
    result, _ = load_and_validate_registry(path)
    assert any("duplicate key" in e for e in result.errors)


def test_missing_registry_file(tmp_path):
    assert main(["--registry", str(tmp_path / "missing.json")]) == 2


def test_passed_entry_requires_evidence():
    data = sample()
    data["entries"][0]["evidence"] = []
    assert any("SCHEMA" in e for e in validate_registry_data(data).errors)


def test_failed_entry_requires_comments():
    data = sample()
    failed = next(e for e in data["entries"] if e["status"] == "FAILED")
    failed.pop("comments")
    assert not validate_registry_data(data).valid


def test_invalid_status_and_sha():
    data = sample()
    data["entries"][0]["status"] = "APPROVED-ISH"
    data["entries"][1]["commit_sha"] = "abc"
    errors = validate_registry_data(data).errors
    assert len([e for e in errors if e.startswith("SCHEMA")]) >= 2


def test_conflicting_pass_for_two_commits():
    data = sample()
    clone = copy.deepcopy(data["entries"][0])
    clone["entry_id"] = "UAT-9999"
    clone["commit_sha"] = "f" * 40
    data["entries"].append(clone)
    assert any(e.startswith("CONFLICT") for e in validate_registry_data(data).errors)


def test_contradictory_status_same_timestamp_fails_closed():
    data = sample()
    clone = copy.deepcopy(data["entries"][0])
    clone.update(entry_id="UAT-9998", status="FAILED", comments="regression")
    data["entries"].append(clone)
    assert any("contradictory" in e for e in validate_registry_data(data).errors)
    assert effective_entry(data, clone["feature_id"], clone["version"])["status"] == "FAILED"


def test_revocation_overrides_pass():
    data = sample()
    passed = next(e for e in data["entries"] if e["feature_id"] == "PAYMENT" and e["status"] == "PASSED"
                  and e["version"] == "2.3.0")
    revoke = copy.deepcopy(passed)
    revoke.update(entry_id="UAT-9997", status="REVOKED", timestamp="2026-11-29T09:00:00Z",
                  comments="security defect found", supersedes=passed["entry_id"])
    data["entries"].append(revoke)
    assert validate_registry_data(data).valid
    assert effective_entry(data, "PAYMENT", "2.3.0")["status"] == "REVOKED"


def test_future_timestamp_rejected():
    data = sample()
    data["entries"][0]["timestamp"] = "2099-01-01T00:00:00Z"
    assert any("future" in e for e in validate_registry_data(data).errors)


def test_naive_timestamp_rejected():
    data = sample()
    data["entries"][0]["timestamp"] = "2026-11-20T10:00:00"
    assert any(e.startswith("TIMESTAMP") for e in validate_registry_data(data).errors)


def test_append_only_history_enforced():
    baseline = sample()
    modified = copy.deepcopy(baseline)
    modified["entries"][0]["approver"]["id"] = "someone.else"
    del modified["entries"][1]
    errors = validate_registry_data(modified, baseline=baseline).errors
    assert any("modified" in e for e in errors) and any("deleted" in e for e in errors)


def test_submitter_cannot_self_approve():
    baseline = sample()
    current = copy.deepcopy(baseline)
    new = copy.deepcopy(current["entries"][0])
    new.update(entry_id="UAT-0100", version="2.5.0", commit_sha="e" * 40, timestamp="2026-11-29T10:00:00Z")
    new["approver"]["id"] = "dev.alice"
    current["entries"].append(new)
    errors = validate_registry_data(current, baseline=baseline, submitter="dev.alice").errors
    assert any(e.startswith("SEGREGATION") for e in errors)


def test_unknown_supersedes_reference():
    data = sample()
    data["entries"][0]["supersedes"] = "UAT-7777"
    assert any(e.startswith("REFERENCE") for e in validate_registry_data(data).errors)


def test_cli_writes_audit(tmp_path):
    audit = tmp_path / "uat.jsonl"
    assert main(["--registry", str(DEFAULT_REGISTRY), "--audit-file", str(audit)]) == 0
    event = json.loads(audit.read_text().splitlines()[0])
    assert event["action"] == "UAT_REGISTRY_VALIDATION" and event["result"] == "PASSED"
