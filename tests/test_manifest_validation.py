"""Release manifest validation: schema, corruption, conflicts, normalisation."""
from __future__ import annotations

import copy

import yaml

from governance_common import DEFAULT_MANIFEST, load_yaml_file
from validate_manifest import load_and_validate_manifest, main, validate_manifest_data


def sample() -> dict:
    return load_yaml_file(DEFAULT_MANIFEST)


def test_sample_manifest_is_valid():
    result, manifest = validate_manifest_data(sample())
    assert result.valid, result.errors
    assert manifest["release_id"] == "RP-2026-12-01"


def test_short_form_features_are_normalised():
    data = sample()
    data["approved_features"] = ["PAYMENT", "CUSTOMER"]
    data["rejected_features"] = ["REPORTING"]
    result, manifest = validate_manifest_data(data)
    assert result.valid, result.errors
    assert manifest["approved_features"] == [{"id": "PAYMENT"}, {"id": "CUSTOMER"}]


def test_corrupt_yaml(tmp_path):
    path = tmp_path / "release-manifest.yaml"
    path.write_text("release_id: RP-2026-12-01\napproved_features: [PAYMENT\n", encoding="utf-8")
    result, manifest = load_and_validate_manifest(path)
    assert manifest is None and any(e.startswith("LOAD:") for e in result.errors)
    assert main(["--manifest", str(path)]) == 2


def test_empty_and_missing_manifest(tmp_path):
    empty = tmp_path / "empty.yaml"
    empty.write_text("   \n", encoding="utf-8")
    assert main(["--manifest", str(empty)]) == 2
    assert main(["--manifest", str(tmp_path / "missing.yaml")]) == 2


def test_duplicate_yaml_key_is_conflicting_data(tmp_path):
    path = tmp_path / "dup.yaml"
    path.write_text(yaml.safe_dump(sample(), sort_keys=False) + "release_id: RP-2026-12-02\n", encoding="utf-8")
    result, _ = load_and_validate_manifest(path)
    assert any("duplicate key" in e for e in result.errors)


def test_feature_both_approved_and_rejected():
    data = sample()
    data["rejected_features"].append({"id": "PAYMENT", "reason": "conflict test"})
    result, _ = validate_manifest_data(data)
    assert any(e.startswith("CONFLICT") for e in result.errors)


def test_duplicate_feature():
    data = sample()
    data["approved_features"].append(copy.deepcopy(data["approved_features"][0]))
    result, _ = validate_manifest_data(data)
    assert any(e.startswith("DUPLICATE") for e in result.errors)


def test_invalid_release_id_and_unknown_field():
    data = sample()
    data["release_id"] = "december-release"
    data["sneaky_override"] = True
    result, _ = validate_manifest_data(data)
    assert len([e for e in result.errors if e.startswith("SCHEMA")]) >= 2


def test_unquoted_version_becomes_float_and_is_rejected(tmp_path):
    text = yaml.safe_dump(sample(), sort_keys=False).replace("version: 2.3.0", "version: 2.3")
    path = tmp_path / "m.yaml"
    path.write_text(text, encoding="utf-8")
    result, _ = load_and_validate_manifest(path)
    assert not result.valid


def test_production_requires_change_ticket():
    data = sample()
    data.pop("change_ticket")
    result, _ = validate_manifest_data(data)
    assert any("change_ticket" in e for e in result.errors)


def test_empty_approved_list():
    data = sample()
    data["approved_features"] = []
    result, _ = validate_manifest_data(data)
    assert not result.valid


def test_base_branch_cannot_be_integration_branch():
    data = sample()
    data["integration_branches"] = ["test", "main"]
    result, _ = validate_manifest_data(data)
    assert any(e.startswith("CONFLICT") for e in result.errors)


def test_future_created_at():
    data = sample()
    data["created_at"] = "2099-01-01T00:00:00Z"
    result, _ = validate_manifest_data(data)
    assert any("future" in e for e in result.errors)


def test_root_must_be_mapping():
    result, manifest = validate_manifest_data(["not", "a", "mapping"])
    assert manifest is None and not result.valid
