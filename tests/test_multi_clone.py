"""Task 7 - Multi-repository support: developer clone A, developer clone B, release manager clone, fresh clone.

No critical metadata may exist only locally. Every clone of the same central repository must reach the same
verdict; local-only state is either ignored by the tools or reported by check_clone_state.py.
"""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from conftest import RELEASE_ID, SCRIPTS, GitSandbox, make_manifest, make_registry

from check_clone_state import check_clone_state
from governance_common import AuditLogger, GitRepo
from test_governance_hardening import entry
from validate_release import run_release_validation

CLONES = ("dev_a", "dev_b", "release_manager", "fresh")


def codes(report):
    return {f["code"] for f in report["findings"]}


def levels(report):
    return {f["code"]: f["level"] for f in report["findings"]}


@pytest.fixture
def cluster(scenario, tmp_path):
    """Central bare repository built from the scenario, and four clones of it."""
    seed, s = scenario
    # A new PAYMENT version, released centrally, but deployed to Stage only in one clone (see below).
    seed.switch("feature/payment")
    seed.git("reset", "-q", "--hard", s["P2"])
    s["P4"] = seed.commit("payment.py", "v4\n", "PAYMENT: v2.4")
    seed.switch("RP-2026-12-02", "main")
    seed.merge(s["P4"], "Release: merge PAYMENT 2.4.0")
    seed.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    seed.switch("main")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed.path), str(origin)], check=True)
    clones = {}
    for name in CLONES:
        subprocess.run(["git", "clone", "-q", str(origin), str(tmp_path / name)], check=True)
        clones[name] = GitSandbox(tmp_path / name)
    return origin, clones, s


def validate(clone, mpath, rpath, ref, **kw):
    return run_release_validation(mpath, rpath, verify_git=True, repo_path=clone.path, base_ref="origin/main",
                                  release_ref=ref, **kw)


def verdict(report):
    v = report.get("verification") or {}
    return report["status"], sorted({e.split(":")[0] for e in report["errors"]}), (v.get("proof") or {}).get(
        "release_digest"), (v.get("certificate") or {}).get("counts")


def add_local_noise(clones, s):
    """What real clones look like: unpushed and diverged local branches with governed names."""
    a, b, rm = clones["dev_a"], clones["dev_b"], clones["release_manager"]
    a.switch("test", "origin/main")                                  # local test that differs from origin/test
    a.switch("RS-2099-01-01", "origin/main")                         # never-pushed "Stage release" of REPORTING
    a.merge(s["R2"], "Stage release: merge REPORTING")
    a.switch("main")
    b.switch(RELEASE_ID, f"origin/{RELEASE_ID}")                     # local RP with an extra, unpushed commit
    b.commit("hotpatch.py", "x\n", "local hotpatch")
    b.switch("main")
    rm.switch("stage", "origin/main")                                # local stage that never saw the RS merge
    rm.switch("main")


# --------------------------------------------------------------------------- #
# Same verdict in every clone
# --------------------------------------------------------------------------- #
def test_every_clone_reaches_the_same_verdict(cluster, write_data):
    _, clones, s = cluster
    add_local_noise(clones, s)
    mpath, rpath = write_data(make_manifest(), make_registry(s))
    for ref, expected in ((RELEASE_ID, "APPROVED"), (f"{RELEASE_ID}-BAD", "BLOCKED")):
        verdicts = {name: verdict(validate(c, mpath, rpath, ref)) for name, c in clones.items()}
        assert {v[0] for v in verdicts.values()} == {expected}, verdicts
        assert len({json.dumps(v) for v in verdicts.values()}) == 1, verdicts


def test_unpushed_stage_deployment_is_not_uat_evidence(cluster, write_data):
    _, clones, s = cluster
    registry = make_registry(s, extra=[entry("UAT-0009", "PAYMENT", "2.4.0", "feature/payment", s["P4"], "PASSED",
                                             "2026-11-27T10:00:00Z")])
    manifest = make_manifest(release_branch="RP-2026-12-02", release_id="RP-2026-12-02", approved=[
        {"id": "PAYMENT", "version": "2.4.0", "branch": "feature/payment"},
        {"id": "CUSTOMER", "version": "1.8.0", "branch": "feature/customer"}])
    mpath, rpath = write_data(manifest, registry)
    rm = clones["release_manager"]
    rm.switch("RS-2026-12-05", "origin/main")                      # "deployed to Stage" - but only in this clone
    rm.merge(s["P4"], "Stage release: merge PAYMENT 2.4.0")
    rm.switch("main")
    for name in ("release_manager", "fresh"):
        report = validate(clones[name], mpath, rpath, "RP-2026-12-02")
        assert report["status"] == "BLOCKED" and "GIT/UNTESTED_APPROVAL" in {e.split(":")[0] for e in report["errors"]}


# --------------------------------------------------------------------------- #
# Clone state: is this clone's copy of central state current?
# --------------------------------------------------------------------------- #
def test_fresh_clone_is_consistent_and_matches_the_server(cluster):
    _, clones, _ = cluster
    report = check_clone_state(GitRepo(clones["fresh"].path))
    assert report["consistent"] and report["in_sync_with_server"], report["findings"]
    digests = {check_clone_state(GitRepo(c.path))["central_state_digest"] for c in clones.values()}
    assert len(digests) == 1


def test_clone_that_missed_a_push_is_stale_until_it_fetches(cluster):
    _, clones, _ = cluster
    b, a = clones["dev_b"], clones["dev_a"]
    b.switch("feature/customer", "origin/feature/customer")
    b.commit("customer.py", "v2\n", "CUSTOMER: v2")
    b.git("push", "-q", "origin", "feature/customer")
    b.switch("feature/new-search", "origin/main")
    b.commit("search.py", "v1\n", "SEARCH: start")
    b.git("push", "-q", "origin", "feature/new-search")
    b.git("push", "-q", "origin", "--delete", "RS-2026-11-19")
    stale = check_clone_state(GitRepo(a.path))
    assert not stale["consistent"] and {"STALE_REF", "REF_NOT_FETCHED", "PRUNABLE_REF"} <= codes(stale)
    assert stale["central_state_digest"] != stale["remote_state_digest"]
    a.git("fetch", "-q", "--prune", "origin")
    fresh = check_clone_state(GitRepo(a.path))
    assert fresh["consistent"] and fresh["in_sync_with_server"], fresh["findings"]


def test_local_branches_with_governed_names_are_reported_not_used(cluster):
    _, clones, s = cluster
    add_local_noise(clones, s)
    report = check_clone_state(GitRepo(clones["dev_a"].path))
    assert levels(report)["LOCAL_ONLY_BRANCH"] == "WARNING" and levels(report)["LOCAL_BRANCH_DIVERGES"] == "WARNING"
    assert report["consistent"]                                      # ignored by the tools, so not a verdict risk


def test_unpushed_governance_data_is_local_only(cluster):
    _, clones, _ = cluster
    a, fresh = clones["dev_a"], clones["fresh"]
    a.commit("release-data/uat-registry.json", '{"entries": []}\n', "registry")
    a.git("push", "-q", "origin", "main")
    fresh.git("pull", "-q", "--ff-only")
    assert check_clone_state(GitRepo(fresh.path))["consistent"]
    (fresh.path / "release-data" / "uat-registry.json").write_text('{"entries": ["edited locally"]}\n')
    edited = check_clone_state(GitRepo(fresh.path))
    assert not edited["consistent"] and levels(edited)["LOCAL_GOVERNANCE_DATA"] == "ERROR"
    fresh.git("commit", "-q", "-am", "registry: local decision")       # committed, still not pushed
    assert "LOCAL_GOVERNANCE_DATA" in codes(check_clone_state(GitRepo(fresh.path)))
    fresh.git("push", "-q", "origin", "main")
    fresh.git("fetch", "-q", "origin")
    assert check_clone_state(GitRepo(fresh.path))["consistent"]


def test_shallow_clone_and_missing_origin_are_reported(cluster, tmp_path, scenario):
    origin, _, _ = cluster
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{origin}", str(shallow)], check=True)
    assert "CLONE_SHALLOW" in codes(check_clone_state(GitRepo(shallow)))
    seed, _ = scenario
    assert "NO_ORIGIN" in codes(check_clone_state(GitRepo(seed.path), offline=True))


def test_unreachable_server_fails_closed_and_offline_is_only_a_warning(cluster):
    _, clones, _ = cluster
    fresh = clones["fresh"]
    fresh.git("remote", "set-url", "origin", str(fresh.path.parent / "gone.git"))
    assert levels(check_clone_state(GitRepo(fresh.path)))["REMOTE_UNREACHABLE"] == "ERROR"
    offline = check_clone_state(GitRepo(fresh.path), offline=True)
    assert offline["consistent"] and levels(offline)["FRESHNESS_UNVERIFIED"] == "WARNING"


# --------------------------------------------------------------------------- #
# Manual governance events are recorded centrally, never only in a local file
# --------------------------------------------------------------------------- #
def append(clone, *extra, env=None):
    return subprocess.run([sys.executable, str(SCRIPTS / "create_audit_report.py"), "--append",
                           "audit/out/manual.jsonl", "--action", "RECOVERY_COMPLETED", "--release-id", RELEASE_ID,
                           "--details", '{"incident": "abc"}', *extra], cwd=clone.path, capture_output=True,
                          text=True, env=env)


def test_local_manual_audit_event_is_refused_or_marked_as_draft(cluster, monkeypatch):
    _, clones, _ = cluster
    rm = clones["release_manager"]
    refused = append(rm)
    assert refused.returncode == 2 and "LOCAL_ONLY" in refused.stderr + refused.stdout
    assert not (rm.path / "audit/out/manual.jsonl").exists()
    assert append(rm, "--local-draft").returncode == 0
    event = json.loads((rm.path / "audit/out/manual.jsonl").read_text().splitlines()[-1])
    assert event["details"]["local_draft"] is True
    assert levels(check_clone_state(GitRepo(rm.path)))["LOCAL_AUDIT_DRAFT"] == "WARNING"


def test_manual_event_that_exists_only_locally_is_an_error(cluster):
    _, clones, _ = cluster
    rm = clones["release_manager"]
    AuditLogger(rm.path / "audit/out/old-manual.jsonl", required=True, source="manual").log(
        "RELEASE_REBUILT", "INFO", release=RELEASE_ID, details={"new": f"{RELEASE_ID}-R2"})
    report = check_clone_state(GitRepo(rm.path))
    assert not report["consistent"] and levels(report)["LOCAL_AUDIT_EVENT"] == "ERROR"


def test_ci_records_manual_events_normally(cluster):
    import os
    _, clones, _ = cluster
    env = {**os.environ, "GITHUB_ACTIONS": "true", "GITHUB_ACTOR": "release.manager"}
    proc = append(clones["fresh"], env=env)
    assert proc.returncode == 0, proc.stderr
    event = json.loads((clones["fresh"].path / "audit/out/manual.jsonl").read_text().splitlines()[-1])
    assert "local_draft" not in event["details"]


def test_governance_record_workflow_is_central_and_published():
    import yaml
    root = SCRIPTS.parent
    wf = yaml.safe_load((root / ".github/workflows/governance-record.yml").read_text())
    publish = yaml.safe_load((root / ".github/workflows/audit-publish.yml").read_text())
    assert wf["name"] in publish[True]["workflow_run"]["workflows"]
    steps = wf["jobs"]["record"]["steps"]
    assert any("default branch" in s.get("name", "") for s in steps)
    assert wf["jobs"]["record"]["environment"] == "governance-records"
    assert not any("${{ inputs." in s.get("run", "") for s in steps)  # inputs only through env (no injection)
