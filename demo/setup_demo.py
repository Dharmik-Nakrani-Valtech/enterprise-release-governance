#!/usr/bin/env python3
"""Build a throw-away demo environment for a live client demonstration.

Creates, under --path (default: ../governance-demo):

    app/        the DEVELOPERS' application repository: a real Git repository reproducing the scenarios,
                with the governance toolkit (scripts/, schemas/, .githooks/) committed on main
    origin.git/ a local bare repository standing in for GitHub Enterprise; feature/payment is
                pushed there at its UAT-approved commit, so the accidental merge is still unpushed
    governance/ the RELEASE OWNER's separate repository: manifest, UAT registry and approver
                allow-list (two-repository demonstration, check_feature_records.py)
    data/       release manifests and UAT registries bound to the repository's real commit SHAs,
                including variants with missing and incomplete records
    audit/      empty folder for the demo's audit trail
    tools/      presenter helpers: explain_report.py, tamper_audit.py

Git history in app/ follows the client process (main -> feature/* -> test for QA; main + selected
features -> RS-YYYY-MM-DD -> stage for UAT; main + UAT-approved features -> RP-YYYY-MM-DD -> main):

    main:               c0
    feature/payment:    c0 - P1 - P2 (UAT PASSED @P2) - M_bad (test merged in!) - P3
    feature/customer:   c0 - C1      (UAT PASSED @C1)
    feature/reporting:  c0 - R1 - R2 (UAT FAILED @R2)
    feature/inventory:  c0 - I1      (team B, on Stage, UAT PENDING)
    feature/search:     c0 - S1      (team C, never deployed, no UAT yet)
    test:               c0 - Mp - Mc - Mr - Mi - T1 (temporary debug code)
    RS-2026-11-19:      main + P2 + C1 + R2 + stage manifest      Stage release 1 (UAT of 3 features)
    RS-2026-11-23:      main + I1 (manifest in data/, see note)   Stage release 2 (team B)
    stage:              main + RS-2026-11-19 + RS-2026-11-23
    feature/payment-reverted:  feature/payment + revert of M_bad      (Scenario C)
    RP-2026-12-01              main + approved P2 + approved C1        (correct)
    RP-2026-12-01-BAD          main + feature/payment HEAD + C1        (contaminated)
    RP-2026-12-01-C            main + payment-reverted tip + C1        (Scenario C)
    RP-2026-12-01-PENDING      main + P2 + C1 + I1 (pending UAT)       (must be blocked)
    production-sim             main + RP-2026-12-01                    (simulated production merge)

The script never deletes anything: it refuses to run if --path already exists.
It only uses demo identities (example.com) and touches nothing outside --path.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

RELEASE_ID = "RP-2026-12-01"
STAGE_ID = "RS-2026-11-19"
STAGE_ID_2 = "RS-2026-11-23"
SHARED = {"integration_branches": ["test", "stage"], "integration_branch_patterns": ["RS-*"],
          "uat_branches": ["stage", "RS-*"], "strict_merges": True}
GOV_ROOT = Path(__file__).resolve().parents[1]


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.env = dict(os.environ)
        # Isolate from the presenter's personal git config (hooks, signing, aliases).
        self.env.update({
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Demo Developer", "GIT_AUTHOR_EMAIL": "developer@example.com",
            "GIT_COMMITTER_NAME": "Demo Developer", "GIT_COMMITTER_EMAIL": "developer@example.com",
        })

    def git(self, *args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=self.path, env=self.env, capture_output=True,
                              text=True, encoding="utf-8", check=False)
        if proc.returncode != 0:
            raise SystemExit(f"git {' '.join(args)} failed:\n{proc.stderr}")
        return proc.stdout.strip()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def commit(self, name: str, content: str, message: str) -> str:
        (self.path / name).write_text(content, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-q", "-m", message)
        return self.head()

    def switch(self, branch: str, start: str | None = None) -> None:
        self.git("switch", "-q", *(["-c", branch, start] if start else [branch]))

    def merge(self, rev: str, message: str) -> str:
        self.git("merge", "-q", "--no-ff", "-m", message, rev)
        return self.head()


def add_release_data(r: Repo, data: Path, manifest_file: str, registry_file: str,
                     release_branch: str | None = None) -> str:
    """Governance-only commit: the release manager records the manifest on the release branch."""
    target = r.path / "release-data"
    target.mkdir(exist_ok=True)
    m = yaml.safe_load((data / manifest_file).read_text(encoding="utf-8"))
    if release_branch:                      # variant branch (suffix allowed): id and branch stay equal
        m["release_branch"] = m["release_id"] = release_branch
    shutil.copy2(data / registry_file, target / "uat-registry.json")
    shutil.copy2(data / "uat-approvers.json", target / "uat-approvers.json")
    m["uat_registry_sha256"] = sha256_of(target / "uat-registry.json")
    (target / "release-manifest.yaml").write_text(yaml.safe_dump(m, sort_keys=False), encoding="utf-8")
    r.git("add", "release-data")
    r.git("commit", "-q", "-m", f"Release {m['release_id']}: record release manifest and UAT registry")
    return r.head()


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_governance_repo(gov: Path, data: Path) -> None:
    """The release owner's SEPARATE repository: records only, no application code."""
    (gov / "release-data").mkdir(parents=True)
    g = Repo(gov)
    g.git("init", "-q", "-b", "main")
    for name in ("release-manifest.yaml", "uat-registry.json", "uat-approvers.json"):
        shutil.copy2(data / name, gov / "release-data" / name)
    (gov / "README.md").write_text("Release owner records: release manifest, UAT registry, approver allow-list.\n"
                                   "Application code lives in ../app (a different repository).\n", encoding="utf-8")
    g.git("add", "-A")
    g.env.update({"GIT_AUTHOR_NAME": "Release Manager", "GIT_AUTHOR_EMAIL": "release.manager@example.com",
                  "GIT_COMMITTER_NAME": "Release Manager", "GIT_COMMITTER_EMAIL": "release.manager@example.com"})
    g.git("commit", "-q", "-m", f"{RELEASE_ID}: UAT decisions and release manifest")


def build_repo(app: Path, data: Path) -> dict[str, str]:
    app.mkdir(parents=True)
    r = Repo(app)
    r.git("init", "-q", "-b", "main")
    r.git("config", "user.name", "Demo Developer")
    r.git("config", "user.email", "developer@example.com")
    s: dict[str, str] = {}
    # The governance toolkit lives in the application repository, as it would in production.
    # Tests are included because the PR Validation workflow runs them on GitHub.
    for sub, pattern in (("scripts", "*.py"), ("schemas", "*.json"), (".githooks", "*"), ("tests", "*.py")):
        (app / sub).mkdir()
        for f in (GOV_ROOT / sub).glob(pattern):
            if f.is_file():
                shutil.copy2(f, app / sub / f.name)
    shutil.copy2(GOV_ROOT / "requirements.txt", app / "requirements.txt")
    # Workflows too, so the same history can be pushed to a GitHub Enterprise sandbox repository.
    shutil.copytree(GOV_ROOT / ".github", app / ".github")
    r.git("add", "scripts", "schemas", ".githooks", ".github", "tests", "requirements.txt")
    s["c0"] = r.commit("README.md", "Demo application\n", "initial: application + release governance toolkit")

    r.switch("feature/payment", "main")
    s["P1"] = r.commit("payment.py", "def pay():\n    return 'v1'\n", "PAYMENT: add payment service")
    s["P2"] = r.commit("payment.py", "def pay():\n    return 'v2'\n\ndef refund():\n    return True\n",
                       "PAYMENT: add refunds")

    r.switch("feature/customer", "main")
    s["C1"] = r.commit("customer.py", "def profile():\n    return {}\n", "CUSTOMER: add customer profile")

    r.switch("feature/reporting", "main")
    s["R1"] = r.commit("reporting.py", "def report():\n    return 'v1'\n", "REPORTING: add report engine")
    s["R2"] = r.commit("reporting.py", "def report():\n    return 'v2'\n\ndef export():\n    return 'wrong totals'\n",
                       "REPORTING: add export")

    # Two more teams share Test: INVENTORY is deployed and waiting for UAT, SEARCH is not deployed yet.
    r.switch("feature/inventory", "main")
    s["I1"] = r.commit("inventory.py", "def stock():\n    return 0\n", "INVENTORY: stock levels")
    r.switch("feature/search", "main")
    s["S1"] = r.commit("search.py", "def search(q):\n    return []\n", "SEARCH: full-text search")

    r.switch("test", "main")
    r.merge(s["P2"], "Merge branch 'feature/payment' into test")
    r.merge("feature/customer", "Merge branch 'feature/customer' into test")
    r.merge("feature/reporting", "Merge branch 'feature/reporting' into test")
    r.merge("feature/inventory", "Merge branch 'feature/inventory' into test")
    s["T1"] = r.commit("debug.cfg", "TEMP_DEBUG=true\n", "temp: enable debug logging for UAT")

    # The accident: test merged into feature/payment, then more work on top.
    r.switch("feature/payment")
    s["M_bad"] = r.merge("test", "Merge branch 'test' into feature/payment")
    s["P3"] = r.commit("payment.py", "def pay():\n    return 'v3'\n\ndef refund():\n    return True\n",
                       "PAYMENT: tweak after merge")

    # Scenario C: someone 'cleans up' by reverting the bad merge.
    r.switch("feature/payment-reverted", "feature/payment")
    r.git("revert", "--no-edit", "-m", "1", s["M_bad"])
    s["reverted"] = r.head()

    # UAT decisions are known now; write the release data bound to these commit IDs.
    write_data(data, s)

    # Stage releases: RS branch from main + the features selected for UAT, merged into stage.
    # Each ends with a governance-only commit of release-data/ so the workflows find the stage manifest.
    r.switch(STAGE_ID, "main")
    r.merge(s["P2"], "Stage release: merge PAYMENT 2.3.0")
    r.merge(s["C1"], "Stage release: merge CUSTOMER 1.8.0")
    r.merge(s["R2"], "Stage release: merge REPORTING 1.1.0")
    s["rs1"] = add_release_data(r, data, "manifest-stage.yaml", "uat-registry-stage.json")
    # KNOWN PROCESS ISSUE: a second RS branch that also commits release-data/ conflicts with the first one
    # on stage (one manifest file per repository). Resolving it would need stage -> RS, which is forbidden.
    # Here RS-2026-11-23 carries code only; validate it with --manifest ../data/manifest-stage-2.yaml.
    # Design options: docs/governance-enhancements.md, "Release records on shared branches".
    r.switch(STAGE_ID_2, "main")
    s["rs2"] = r.merge(s["I1"], "Stage release: merge INVENTORY 0.9.0")
    r.switch("stage", "main")
    r.merge(STAGE_ID, f"Merge pull request #110 from {STAGE_ID}")
    s["stage"] = r.merge(STAGE_ID_2, f"Merge pull request #111 from {STAGE_ID_2}")

    # Production releases. Each ends with a governance-only commit of release-data/.
    r.switch(RELEASE_ID, "main")
    r.merge(s["P2"], "Release: merge PAYMENT 2.3.0")
    r.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    s["release_good"] = add_release_data(r, data, "release-manifest.yaml", "uat-registry.json")

    r.switch(f"{RELEASE_ID}-BAD", "main")
    r.merge("feature/payment", "Release: merge feature/payment HEAD")
    r.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    s["release_bad"] = add_release_data(r, data, "release-manifest.yaml", "uat-registry.json",
                                        release_branch=f"{RELEASE_ID}-BAD")

    r.switch(f"{RELEASE_ID}-C", "main")
    r.merge(s["reverted"], "Release: merge PAYMENT 2.4.0 (reverted branch)")
    r.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    s["release_c"] = add_release_data(r, data, "manifest-scenario-c.yaml", "uat-registry-scenario-c.json")

    r.switch(f"{RELEASE_ID}-PENDING", "main")
    r.merge(s["P2"], "Release: merge PAYMENT 2.3.0")
    r.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    r.merge(s["I1"], "Release: merge INVENTORY (UAT still pending)")
    s["release_pending"] = add_release_data(r, data, "release-manifest.yaml", "uat-registry.json",
                                            release_branch=f"{RELEASE_ID}-PENDING")

    r.switch("production-sim", "main")
    s["production"] = r.merge(RELEASE_ID, f"Merge pull request #120 from {RELEASE_ID}")

    r.switch("main")
    return s


def build_origin(root: Path, s: dict[str, str]) -> None:
    """Local bare repository standing in for GitHub Enterprise."""
    origin = root / "origin.git"
    Repo(root).git("init", "-q", "--bare", "-b", "main", str(origin))
    app = Repo(root / "app")
    app.git("remote", "add", "origin", str(origin))
    branches = [b for b in app.git("for-each-ref", "--format=%(refname:short)", "refs/heads/").splitlines()
                if b != "feature/payment"]
    # --no-verify only here: seeding a throw-away local bare repository with a history that CONTAINS the accident
    # the hooks are meant to stop. Never a pattern for real repositories (docs/security-review.md §5).
    app.git("push", "-q", "--no-verify", "origin", *branches)
    # The developer pushed feature/payment when it passed UAT; the accidental merge is still local.
    app.git("push", "-q", "--no-verify", "origin", f"{s['P2']}:refs/heads/feature/payment")
    app.git("fetch", "-q", "origin")
    app.git("branch", "-q", "--set-upstream-to=origin/feature/payment", "feature/payment")


def entry(eid, fid, version, branch, sha, status, ts, approver, prs, comments=None, supersedes=None):
    e = {"entry_id": eid, "feature_id": fid, "version": version, "branch": branch, "commit_sha": sha,
         "status": status,
         "approver": {"id": approver, "name": approver.replace(".", " ").title(), "role": "UAT Lead"},
         "timestamp": ts, "environment": "uat", "pull_requests": prs, "work_items": [f"{fid[:3]}-{prs[0]}"],
         "evidence": [] if status == "PENDING" else
         [{"type": "test-report", "uri": f"https://evidence.example.com/uat/{eid}",
           "sha256": hashlib.sha256(eid.encode()).hexdigest()}]}
    if comments:
        e["comments"] = comments
    if supersedes:
        e["supersedes"] = supersedes
    return e


def registry(entries: list[dict]) -> dict:
    return {"schema_version": "1.0", "registry_id": "UAT-REGISTRY-DEMO",
            "updated_at": "2026-11-29T09:00:00Z", "entries": entries}


def manifest(approved: list[dict], rejected: list[dict], release_branch: str = RELEASE_ID) -> dict:
    return {"schema_version": "1.0", "release_id": release_branch, "title": "December payments release",
            "target_environment": "production", "base_branch": "main", "release_branch": release_branch,
            **SHARED, "change_ticket": "CHG-20261201",
            "created_by": "release.manager", "created_at": "2026-11-29T10:00:00Z",
            "approved_features": approved, "rejected_features": rejected}


def stage_manifest(release_id: str, selected: list[dict], created_at: str) -> dict:
    """Stage release: features SELECTED for UAT (their UAT is still PENDING), deployed to Stage."""
    return {"schema_version": "1.0", "release_id": release_id, "title": f"Stage release {release_id}",
            "target_environment": "stage", "base_branch": "main", "release_branch": release_id, **SHARED,
            "created_by": "release.manager", "created_at": created_at,
            "approved_features": selected, "rejected_features": []}


REPORTING_REJ = {"id": "REPORTING", "version": "1.1.0", "branch": "feature/reporting", "reason": "Failed UAT (DEF-881)"}


def write_data(data: Path, s: dict[str, str]) -> None:
    data.mkdir(parents=True)
    PAYMENT = {"id": "PAYMENT", "version": "2.3.0", "branch": "feature/payment", "commit_sha": s["P2"],
               "pull_requests": [101], "approval": {"uat_entry_id": "UAT-0004", "approved_by": "uat.lead.a",
                                                    "approved_at": "2026-11-20T10:00:00Z"}}
    CUSTOMER = {"id": "CUSTOMER", "version": "1.8.0", "branch": "feature/customer", "commit_sha": s["C1"],
                "pull_requests": [102], "approval": {"uat_entry_id": "UAT-0005", "approved_by": "uat.lead.b",
                                                     "approved_at": "2026-11-21T10:00:00Z"}}
    # The registry grows append-only: selected for Stage (PENDING), then the UAT decisions taken on Stage.
    at_stage_release = [
        entry("UAT-0001", "PAYMENT", "2.3.0", "feature/payment", s["P2"], "PENDING",
              "2026-11-18T10:00:00Z", "uat.lead.a", [101]),
        entry("UAT-0002", "CUSTOMER", "1.8.0", "feature/customer", s["C1"], "PENDING",
              "2026-11-18T10:05:00Z", "uat.lead.b", [102]),
        entry("UAT-0003", "REPORTING", "1.1.0", "feature/reporting", s["R2"], "PENDING",
              "2026-11-18T10:10:00Z", "uat.lead.a", [103]),
    ]
    base = at_stage_release + [
        entry("UAT-0004", "PAYMENT", "2.3.0", "feature/payment", s["P2"], "PASSED",
              "2026-11-20T10:00:00Z", "uat.lead.a", [101]),
        entry("UAT-0005", "CUSTOMER", "1.8.0", "feature/customer", s["C1"], "PASSED",
              "2026-11-21T10:00:00Z", "uat.lead.b", [102]),
        entry("UAT-0006", "REPORTING", "1.1.0", "feature/reporting", s["R2"], "FAILED",
              "2026-11-22T10:00:00Z", "uat.lead.a", [103], comments="Export totals incorrect (DEF-881)"),
        entry("UAT-0007", "INVENTORY", "0.9.0", "feature/inventory", s["I1"], "PENDING",
              "2026-11-23T10:00:00Z", "uat.lead.c", [106]),
    ]

    def dump_yaml(name, obj):
        (data / name).write_text(yaml.safe_dump(obj, sort_keys=False), encoding="utf-8")

    def dump_json(name, obj):
        (data / name).write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")

    dump_json("uat-approvers.json", {"schema_version": "1.0", "approvers": [
        {"id": "uat.lead.a", "name": "Payments and Reporting UAT Lead", "features": ["PAYMENT", "REPORTING"]},
        {"id": "uat.lead.b", "name": "Customer UAT Lead", "features": ["CUSTOMER", "PAYMENT"]},
        {"id": "uat.lead.c", "name": "Inventory and Search UAT Lead", "features": ["INVENTORY", "SEARCH"]},
    ]})

    # Stage releases (RS): selected features with PENDING UAT.
    dump_json("uat-registry-stage.json", registry(at_stage_release))
    dump_yaml("manifest-stage.yaml", stage_manifest(STAGE_ID, [
        {"id": "PAYMENT", "version": "2.3.0"}, {"id": "CUSTOMER", "version": "1.8.0"},
        {"id": "REPORTING", "version": "1.1.0"}], "2026-11-18T12:00:00Z"))
    dump_yaml("manifest-stage-2.yaml", stage_manifest(STAGE_ID_2, [{"id": "INVENTORY", "version": "0.9.0"}],
                                                      "2026-11-23T12:00:00Z"))

    # Happy path (registry pinned in the manifest, as production requires)
    dump_json("uat-registry.json", registry(base))
    pin = sha256_of(data / "uat-registry.json")
    dump_yaml("release-manifest.yaml", {**manifest([PAYMENT, CUSTOMER], [REPORTING_REJ]), "uat_registry_sha256": pin})

    # Two-repository demo: records as the developers left them - INVENTORY never recorded although it is
    # deployed to Stage, CUSTOMER approved without work items, a SEARCH approval for a commit never on Stage.
    incomplete = [e for e in json.loads(json.dumps(base)) if e["feature_id"] != "INVENTORY"]
    for e in incomplete:
        if e["feature_id"] == "CUSTOMER":
            e.pop("work_items")
    incomplete.append(entry("UAT-0008", "SEARCH", "1.0.0", "feature/search", s["S1"], "PASSED",
                            "2026-11-24T10:00:00Z", "uat.lead.c", [107]))
    dump_json("uat-registry-incomplete.json", registry(incomplete))

    # Act 6: data failures
    dump_yaml("manifest-rejected-included.yaml", manifest(
        [PAYMENT, CUSTOMER, {"id": "REPORTING", "version": "1.1.0", "branch": "feature/reporting", "commit_sha": s["R2"],
          "pull_requests": [103]}], []))
    dump_yaml("manifest-missing-uat.yaml", manifest(
        [PAYMENT, CUSTOMER, {"id": "SEARCH", "version": "1.0.0", "branch": "feature/search", "pull_requests": [104]}],
        [REPORTING_REJ]))
    (data / "manifest-corrupt.yaml").write_text(
        "schema_version: '1.0'\nrelease_id: RP-2026-12-01\napproved_features:\n  - id: PAYMENT\n    version: 2.3.0\n"
        "  - id: CUSTOMER\n   version: [1.8.0\n", encoding="utf-8")
    (data / "uat-registry-corrupt.json").write_text(json.dumps(registry(base), indent=2)[:600], encoding="utf-8")
    edited = json.loads(json.dumps(base))
    failed = next(e for e in edited if e["entry_id"] == "UAT-0006")
    failed["status"] = "PASSED"
    failed.pop("comments", None)
    dump_json("uat-registry-history-edited.json", registry(edited))

    # Scenario C: UAT (wrongly) approves the reverted branch tip as PAYMENT 2.4.0
    dump_json("uat-registry-scenario-c.json", registry(base + [
        entry("UAT-0009", "PAYMENT", "2.4.0", "feature/payment-reverted", s["reverted"], "PASSED",
              "2026-11-27T10:00:00Z", "uat.lead.b", [105])]))
    dump_yaml("manifest-scenario-c.yaml", manifest(
        [{"id": "PAYMENT", "version": "2.4.0", "branch": "feature/payment-reverted", "commit_sha": s["reverted"],
          "pull_requests": [105]}, CUSTOMER],
        [REPORTING_REJ], release_branch=f"{RELEASE_ID}-C"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--path", type=Path, default=Path("..") / "governance-demo")
    args = parser.parse_args()
    root = args.path.resolve()
    if root.exists():
        print(f"Refusing to overwrite existing folder: {root}\n"
              f"Choose a new --path (for example ../governance-demo-2). Nothing was changed.", file=sys.stderr)
        return 2
    s = build_repo(root / "app", root / "data")
    build_origin(root, s)
    build_governance_repo(root / "governance", root / "data")
    (root / "data" / "commit-map.json").write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")
    (root / "audit").mkdir()
    (root / "tools").mkdir()
    for helper in ("explain_report.py", "tamper_audit.py"):
        shutil.copy2(GOV_ROOT / "demo" / helper, root / "tools" / helper)
    print(f"Demo environment ready: {root}")
    for k in ("P2", "C1", "R2", "I1", "S1", "M_bad", "P3", "reverted", "rs1", "rs2", "stage", "release_good", "release_bad",
              "release_pending", "production"):
        print(f"  {k:<13} {s[k][:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
