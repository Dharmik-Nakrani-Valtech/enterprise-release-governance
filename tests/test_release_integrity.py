"""Task 5 - Release integrity verification.

    Production Release = Approved Feature Versions - Rejected Features - Foreign Test Artifacts
                         (+ assembly merges + governance-data commits, which carry no product code)

verify_release_contents.py proves it and emits a per-commit certificate; verify_release_certificate.py
re-checks that certificate independently from git alone.
"""
from __future__ import annotations

import copy
import json
import subprocess
import sys

import pytest

from conftest import RELEASE_ID, SCRIPTS, make_manifest, make_registry

from governance_common import GitRepo
from verify_release_certificate import extract_certificate, verify_certificate
from verify_release_contents import FeatureRef, certificate_digest, verify_release_contents

INTEGRATION = ["test", "stage", "RS-2026-11-19"]


def codes(messages):
    return {m.split(":")[0].split("/")[-1] for m in messages}


def prove(repo, s, ref):
    return verify_release_contents(
        GitRepo(repo.path), base_ref="main", release_ref=ref,
        approved=[FeatureRef("PAYMENT", s["P2"], "2.3.0"), FeatureRef("CUSTOMER", s["C1"], "1.8.0")],
        rejected=[FeatureRef("REPORTING", s["R2"], "1.1.0")], integration_refs=INTEGRATION)


def recheck(repo, certificate, **kw):
    return verify_certificate(GitRepo(repo.path), certificate, **kw)


def classes(certificate):
    return {e["sha"]: e["class"] for e in certificate["entries"]}


def forge(certificate, **changes):
    """What an attacker who edits the certificate would do: change it and recompute its digest."""
    forged = copy.deepcopy(certificate)
    forged.update(changes)
    forged["certificate_digest"] = certificate_digest(forged)
    return forged


# --------------------------------------------------------------------------- #
# The equation holds for a correct release, commit by commit
# --------------------------------------------------------------------------- #
def test_correct_release_satisfies_the_equation_with_a_complete_certificate(scenario):
    repo, s = scenario
    report = prove(repo, s, RELEASE_ID)
    cert = report["certificate"]
    assert report["valid"] and report["proof"]["holds"] and cert["holds"]
    assert classes(cert) == {s["P1"]: "APPROVED", s["P2"]: "APPROVED", s["C1"]: "APPROVED",
                             s["RLm1"]: "ASSEMBLY_MERGE", s["RLm2"]: "ASSEMBLY_MERGE"}
    features = {e["sha"]: e.get("features") for e in cert["entries"]}
    assert features[s["P1"]] == ["PAYMENT"] and features[s["C1"]] == ["CUSTOMER"]
    assert cert["counts"]["REJECTED"] == cert["counts"]["TEST_ARTIFACT"] == cert["counts"]["UNATTRIBUTED"] == 0
    assert cert["release_digest"] == report["proof"]["release_digest"] == report["proof"]["expected_digest"]
    assert report["proof"]["certificate_digest"] == cert["certificate_digest"] == certificate_digest(cert)


def test_independent_recheck_accepts_the_correct_release(scenario):
    repo, s = scenario
    check = recheck(repo, prove(repo, s, RELEASE_ID)["certificate"], expect_release_ref=RELEASE_ID)
    assert check["verified"], check["errors"]
    assert set(check["checks"].values()) == {"PASS"}


# --------------------------------------------------------------------------- #
# The contaminated release (test -> feature/payment, then branch head released)
# --------------------------------------------------------------------------- #
def test_contaminated_release_certificate_names_every_foreign_commit(scenario):
    repo, s = scenario
    report = prove(repo, s, f"{RELEASE_ID}-BAD")
    cert = report["certificate"]
    assert not report["valid"] and not cert["holds"]
    cls = classes(cert)
    assert cls[s["R1"]] == cls[s["R2"]] == "REJECTED"                     # failed-UAT feature
    assert cls[s["Mp"]] == cls[s["Mc"]] == cls[s["Mr"]] == "TEST_ARTIFACT"  # test's merges
    assert cls[s["T1"]] == "TEST_ARTIFACT"                                  # temporary code on test
    assert cls[s["M_bad"]] in {"UNATTRIBUTED", "TEST_ARTIFACT"} and cls[s["P3"]] == "UNATTRIBUTED"
    rejected = next(e for e in cert["entries"] if e["sha"] == s["R2"])
    assert rejected["features"] == ["REPORTING"]


def test_independent_recheck_rejects_the_contaminated_release(scenario):
    repo, s = scenario
    check = recheck(repo, prove(repo, s, f"{RELEASE_ID}-BAD")["certificate"])
    assert not check["verified"]
    assert {"CERT_NOT_PROVEN", "CERT_VIOLATION", "CERT_REJECTED_PRESENT", "CERT_TEST_PRESENT"} <= codes(check["errors"])


def test_direct_commit_on_the_release_branch_is_unattributed(scenario):
    repo, s = scenario
    repo.switch(f"{RELEASE_ID}-HACK", RELEASE_ID)
    hack = repo.commit("hotpatch.py", "x\n", "quick fix")
    repo.switch("main")
    cert = prove(repo, s, f"{RELEASE_ID}-HACK")["certificate"]
    assert classes(cert)[hack] == "UNATTRIBUTED" and not cert["holds"]


def test_governance_commit_is_certified_as_governance(scenario):
    repo, s = scenario
    repo.switch(f"{RELEASE_ID}-GOV", RELEASE_ID)
    gov = repo.commit("release-data/release-manifest.yaml", "release_id: x\n", "release: record manifest")
    repo.switch("main")
    report = prove(repo, s, f"{RELEASE_ID}-GOV")
    assert report["valid"] and classes(report["certificate"])[gov] == "GOVERNANCE"
    assert recheck(repo, report["certificate"])["verified"]


# --------------------------------------------------------------------------- #
# The certificate cannot be edited into a pass
# --------------------------------------------------------------------------- #
def test_editing_the_certificate_without_its_digest_is_detected(scenario):
    repo, s = scenario
    cert = copy.deepcopy(prove(repo, s, RELEASE_ID)["certificate"])
    cert["entries"][0]["class"] = "GOVERNANCE"
    assert "CERT_TAMPERED" in codes(recheck(repo, cert)["errors"])


def test_forged_contaminated_certificate_still_fails_from_git(scenario):
    repo, s = scenario
    cert = prove(repo, s, f"{RELEASE_ID}-BAD")["certificate"]
    entries = [{"sha": e["sha"], "class": "APPROVED", "features": ["PAYMENT"]} for e in cert["entries"]]
    check = recheck(repo, forge(cert, holds=True, entries=entries))
    assert "CERT_TAMPERED" not in codes(check["errors"])                 # the forger fixed the digest...
    assert {"CERT_APPROVED_CLAIM", "CERT_REJECTED_PRESENT", "CERT_TEST_PRESENT"} <= codes(check["errors"])


def test_forged_governance_claim_for_code_fails(scenario):
    repo, s = scenario
    repo.switch(f"{RELEASE_ID}-HACK", RELEASE_ID)
    hack = repo.commit("hotpatch.py", "x\n", "quick fix")
    repo.switch("main")
    cert = prove(repo, s, f"{RELEASE_ID}-HACK")["certificate"]
    entries = [dict(e, **{"class": "GOVERNANCE"}) if e["sha"] == hack else e for e in cert["entries"]]
    check = recheck(repo, forge(cert, holds=True, entries=entries))
    assert codes(check["errors"]) == {"CERT_GOVERNANCE_CLAIM"}


def test_hiding_a_commit_from_the_certificate_is_detected(scenario):
    repo, s = scenario
    cert = prove(repo, s, RELEASE_ID)["certificate"]
    check = recheck(repo, forge(cert, entries=cert["entries"][1:]))
    assert "CERT_COVERAGE" in codes(check["errors"])


def test_release_branch_moved_after_certification_is_stale(scenario):
    repo, s = scenario
    cert = prove(repo, s, RELEASE_ID)["certificate"]
    repo.switch(RELEASE_ID)
    repo.commit("late.py", "x\n", "late change after the gate")
    repo.switch("main")
    check = recheck(repo, cert, expect_release_ref=RELEASE_ID)
    assert codes(check["errors"]) == {"CERT_STALE"}


@pytest.mark.parametrize("document", [{}, {"certificate": {"certificate_version": 99}}, {"verification": {}}])
def test_missing_or_unsupported_certificate_fails_closed(scenario, document):
    repo, _ = scenario
    check = recheck(repo, extract_certificate(document))
    assert not check["verified"] and "CERT_FORMAT" in codes(check["errors"])


# --------------------------------------------------------------------------- #
# As a release manager runs it: gate report in, independent verdict out
# --------------------------------------------------------------------------- #
def test_release_manager_rechecks_the_gate_report_from_the_command_line(scenario, write_data, tmp_path):
    repo, s = scenario
    mpath, rpath = write_data(make_manifest(), make_registry(s))

    def run(script, *args):
        return subprocess.run([sys.executable, str(SCRIPTS / script), *args], cwd=repo.path,
                              capture_output=True, text=True)

    results = {}
    for ref in (RELEASE_ID, f"{RELEASE_ID}-BAD"):
        out = tmp_path / f"{ref}.json"
        run("validate_release.py", "--manifest", str(mpath), "--registry", str(rpath), "--verify-git",
            "--repo", str(repo.path), "--base-ref", "main", "--release-ref", ref, "--output", str(out))
        assert extract_certificate(json.loads(out.read_text()))["release_sha"]
        audit = tmp_path / f"{ref}.jsonl"
        proc = run("verify_release_certificate.py", "--repo", str(repo.path), "--certificate", str(out),
                   "--expect-release-ref", ref, "--audit-file", str(audit), "--audit-required")
        event = json.loads(audit.read_text().splitlines()[-1])
        results[ref] = (proc.returncode, event["action"], event["result"])
    assert results[RELEASE_ID] == (0, "RELEASE_CERTIFICATE_VERIFICATION", "PASSED")
    assert results[f"{RELEASE_ID}-BAD"] == (1, "RELEASE_CERTIFICATE_VERIFICATION", "FAILED")
