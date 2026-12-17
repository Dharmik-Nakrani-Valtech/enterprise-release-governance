"""Shared fixtures: builds real git repositories reproducing the governance scenarios.

Topology created by `scenario` (client process: QA on test, UAT on Stage via RS[0-9]*):

    main:              c0
    feature/payment:   c0 - P1 - P2 (UAT PASSED @P2) - M_bad(test merged in!) - P3
    feature/customer:  c0 - C1      (UAT PASSED @C1)
    feature/reporting: c0 - R1 - R2 (UAT FAILED @R2)
    test:              c0 - Mp(payment@P2) - Mc(customer) - Mr(reporting) - T1(temp debug)   QA
    RS19112026:     c0 - merge P2 - merge C1 - merge R2       Stage release (selected features)
    stage:             c0 - merge RS19112026                    UAT happens here
    RP01122026      : c0 - merge P2 - merge C1            (correct Production release)
    RP01122026_BAD  : c0 - merge payment HEAD - merge C1  (contaminated)
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

RELEASE_ID = "RP01122026"
STAGE_RELEASE_ID = "RS19112026"


class GitSandbox:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True, exist_ok=True)

    def git(self, *args: str, cwd: Path | None = None) -> str:
        proc = subprocess.run(["git", *args], cwd=cwd or self.path, capture_output=True, text=True,
                              encoding="utf-8", check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")
        return proc.stdout.strip()

    def init(self) -> "GitSandbox":
        self.git("init", "-q", "-b", "main")
        return self

    def commit(self, filename: str, content: str, message: str) -> str:
        target = self.path / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.git("add", filename)
        self.git("commit", "-q", "-m", message)
        return self.head()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def switch(self, branch: str, start: str | None = None) -> None:
        if start:
            self.git("switch", "-q", "-c", branch, start)
        else:
            self.git("switch", "-q", branch)

    def merge(self, rev: str, message: str) -> str:
        self.git("merge", "-q", "--no-ff", "-m", message, rev)
        return self.head()


@pytest.fixture(autouse=True)
def hermetic_git(tmp_path_factory, monkeypatch):
    """Isolate from the developer's git config (hooks, signing, aliases)."""
    cfg = tmp_path_factory.mktemp("gitcfg") / "gitconfig"
    cfg.write_text("[user]\n\tname = Test Bot\n\temail = test-bot@example.com\n[init]\n\tdefaultBranch = main\n",
                   encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("RELEASE_GOVERNANCE_ACTOR", "pytest")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("GITHUB_ACTOR", raising=False)


@pytest.fixture
def scenario(tmp_path):
    repo = GitSandbox(tmp_path / "repo").init()
    s: dict[str, str] = {}
    s["c0"] = repo.commit("README.md", "app\n", "initial")

    repo.switch("feature/payment", "main")
    s["P1"] = repo.commit("payment.py", "v1\n", "PAYMENT: add payment service")
    s["P2"] = repo.commit("payment.py", "v2\n", "PAYMENT: add refunds")

    repo.switch("feature/customer", "main")
    s["C1"] = repo.commit("customer.py", "v1\n", "CUSTOMER: add customer profile")

    repo.switch("feature/reporting", "main")
    s["R1"] = repo.commit("reporting.py", "v1\n", "REPORTING: add report engine")
    s["R2"] = repo.commit("reporting.py", "v2\n", "REPORTING: add export")

    repo.switch("test", "main")
    s["Mp"] = repo.merge(s["P2"], "Merge branch 'feature/payment' into test")
    s["Mc"] = repo.merge("feature/customer", "Merge branch 'feature/customer' into test")
    s["Mr"] = repo.merge("feature/reporting", "Merge branch 'feature/reporting' into test")
    s["T1"] = repo.commit("debug.cfg", "TEMP_DEBUG=true\n", "temp: enable debug logging for UAT")

    # Stage release: RS branch cut from stage + selected feature commits -> stage, where UAT runs.
    repo.switch("stage", "main")
    repo.switch(STAGE_RELEASE_ID, "stage")
    s["RSm1"] = repo.merge(s["P2"], "Stage release: merge PAYMENT 2.3.0")
    s["RSm2"] = repo.merge(s["C1"], "Stage release: merge CUSTOMER 1.8.0")
    s["RSm3"] = repo.merge(s["R2"], "Stage release: merge REPORTING 1.1.0")
    repo.switch("stage")
    s["STm"] = repo.merge(STAGE_RELEASE_ID, f"Merge branch '{STAGE_RELEASE_ID}' into stage")

    # The accident: test -> feature/payment
    repo.switch("feature/payment")
    s["M_bad"] = repo.merge("test", "Merge branch 'test' into feature/payment")
    s["P3"] = repo.commit("payment.py", "v3\n", "PAYMENT: tweak after merge")

    # Correct release assembled from UAT-approved SHAs
    repo.switch(RELEASE_ID, "main")
    s["RLm1"] = repo.merge(s["P2"], "Release: merge PAYMENT 2.3.0")
    s["RLm2"] = repo.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    s["release_good"] = repo.head()

    # Contaminated release assembled from branch heads
    repo.switch(f"{RELEASE_ID}_BAD", "main")
    repo.merge("feature/payment", "Release: merge feature/payment HEAD")
    repo.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    s["release_bad"] = repo.head()

    repo.switch("main")
    return repo, s


def make_registry(s: dict[str, str], *, extra: list[dict] | None = None, payment_sha: str | None = None) -> dict:
    def entry(eid, fid, version, branch, sha, status, ts, approver="uat.lead.a", comments=None, prs=None):
        e = {"entry_id": eid, "feature_id": fid, "version": version, "branch": branch, "commit_sha": sha,
             "status": status, "approver": {"id": approver, "name": "UAT Lead", "role": "UAT Lead"},
             "timestamp": ts, "environment": "uat", "pull_requests": prs or [101],
             "evidence": [{"type": "test-report", "uri": f"https://evidence.example.com/{eid}"}]}
        if comments:
            e["comments"] = comments
        return e

    entries = [
        entry("UAT-0001", "PAYMENT", "2.3.0", "feature/payment", payment_sha or s["P2"], "PASSED",
              "2026-11-20T10:00:00Z", prs=[101]),
        entry("UAT-0002", "CUSTOMER", "1.8.0", "feature/customer", s["C1"], "PASSED",
              "2026-11-21T10:00:00Z", approver="uat.lead.b", prs=[102]),
        entry("UAT-0003", "REPORTING", "1.1.0", "feature/reporting", s["R2"], "FAILED",
              "2026-11-22T10:00:00Z", comments="Export totals incorrect (DEF-881)", prs=[103]),
    ]
    entries += extra or []
    return {"schema_version": "1.0", "registry_id": "UAT-REGISTRY-TEST",
            "updated_at": "2026-11-25T00:00:00Z", "entries": entries}


def make_manifest(*, approved=None, rejected=None, release_branch=RELEASE_ID, **overrides) -> dict:
    manifest = {
        "schema_version": "1.0", "release_id": RELEASE_ID, "title": "Test release",
        "target_environment": "production", "base_branch": "main", "release_branch": release_branch,
        "integration_branches": ["test", "stage"], "change_ticket": "CHG-1001",
        "created_by": "release.manager", "created_at": "2026-11-28T10:00:00Z",
        "approved_features": approved if approved is not None else [
            {"id": "PAYMENT", "version": "2.3.0", "branch": "feature/payment", "pull_requests": [101]},
            {"id": "CUSTOMER", "version": "1.8.0", "branch": "feature/customer", "pull_requests": [102]},
        ],
        "rejected_features": rejected if rejected is not None else [
            {"id": "REPORTING", "version": "1.1.0", "branch": "feature/reporting", "reason": "Failed UAT"},
        ],
    }
    if overrides.get("target_environment") == "stage" and "base_branch" not in overrides:
        # Stage releases are cut from stage; stage is their base, not a foreign branch.
        manifest.update(base_branch="stage", integration_branches=["test"])
    manifest.update(overrides)
    return manifest


@pytest.fixture
def write_data(tmp_path):
    def _write(manifest: dict, registry: dict) -> tuple[Path, Path]:
        data = tmp_path / "data"
        data.mkdir(exist_ok=True)
        mpath, rpath = data / "release-manifest.yaml", data / "uat-registry.json"
        mpath.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
        rpath.write_text(json.dumps(registry, indent=2), encoding="utf-8")
        return mpath, rpath
    return _write


CLONES = ("dev_a", "dev_b", "release_manager", "fresh")


@pytest.fixture
def cluster(scenario, tmp_path):
    """Central bare repository built from the scenario, and four clones of it."""
    seed, s = scenario
    # A new PAYMENT version, released centrally, but deployed to Stage only in one clone (see below).
    seed.switch("feature/payment")
    seed.git("reset", "-q", "--hard", s["P2"])
    s["P4"] = seed.commit("payment.py", "v4\n", "PAYMENT: v2.4")
    seed.switch("RP02122026", "main")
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
