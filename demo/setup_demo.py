#!/usr/bin/env python3
"""Build a throw-away demo environment for a live client demonstration.

Creates, under --path (default: ../governance-demo):

    app/        the developer's working copy: a real Git repository reproducing the scenarios,
                with the governance toolkit (scripts/, schemas/, .githooks/) committed on main
    origin.git/ a local bare repository standing in for GitHub Enterprise; feature/payment is
                pushed there at its UAT-approved commit, so the accidental merge is still unpushed
    data/       release manifests and UAT registries bound to the repository's real commit SHAs
    audit/      empty folder for the demo's audit trail
    tools/      presenter helpers: explain_report.py, tamper_audit.py

Git history in app/ (same topology as tests/conftest.py):

    main:               c0
    feature/payment:    c0 - P1 - P2 (UAT PASSED @P2) - M_bad (test merged in!) - P3
    feature/customer:   c0 - C1      (UAT PASSED @C1)
    feature/reporting:  c0 - R1 - R2 (UAT FAILED @R2)
    test:               c0 - Mp - Mc - Mr - T1 (temporary debug code)
    feature/payment-reverted:  feature/payment + revert of M_bad      (Scenario C)
    release/RP-2026-12-01      main + approved P2 + approved C1        (correct)
    release/RP-2026-12-01-BAD  main + feature/payment HEAD + C1        (contaminated)
    release/RP-2026-12-01-C    main + payment-reverted tip + C1        (Scenario C)
    production-sim             main + release/RP-2026-12-01            (simulated production merge)

The script never deletes anything: it refuses to run if --path already exists.
It only uses demo identities (example.com) and touches nothing outside --path.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

RELEASE_ID = "RP-2026-12-01"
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
    if release_branch:
        m["release_branch"] = release_branch
    (target / "release-manifest.yaml").write_text(yaml.safe_dump(m, sort_keys=False), encoding="utf-8")
    shutil.copy2(data / registry_file, target / "uat-registry.json")
    r.git("add", "release-data")
    r.git("commit", "-q", "-m", f"Release {RELEASE_ID}: record release manifest and UAT registry")
    return r.head()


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

    r.switch("test", "main")
    r.merge(s["P2"], "Merge branch 'feature/payment' into test")
    r.merge("feature/customer", "Merge branch 'feature/customer' into test")
    r.merge("feature/reporting", "Merge branch 'feature/reporting' into test")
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

    # Releases. Each ends with a governance-only commit of release-data/, as a release manager would make,
    # so the GitHub workflows find the manifest on the release branch.
    r.switch(f"release/{RELEASE_ID}", "main")
    r.merge(s["P2"], "Release: merge PAYMENT 2.3.0")
    r.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    s["release_good"] = add_release_data(r, data, "release-manifest.yaml", "uat-registry.json")

    r.switch(f"release/{RELEASE_ID}-BAD", "main")
    r.merge("feature/payment", "Release: merge feature/payment HEAD")
    r.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    s["release_bad"] = add_release_data(r, data, "release-manifest.yaml", "uat-registry.json",
                                        release_branch=f"release/{RELEASE_ID}-BAD")

    r.switch(f"release/{RELEASE_ID}-C", "main")
    r.merge(s["reverted"], "Release: merge PAYMENT 2.4.0 (reverted branch)")
    r.merge(s["C1"], "Release: merge CUSTOMER 1.8.0")
    s["release_c"] = add_release_data(r, data, "manifest-scenario-c.yaml", "uat-registry-scenario-c.json")

    r.git("branch", "stage", "main")
    r.switch("production-sim", "main")
    s["production"] = r.merge(f"release/{RELEASE_ID}", f"Merge pull request #120 from release/{RELEASE_ID}")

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
    app.git("push", "-q", "--no-verify", "origin", *branches)
    # The developer pushed feature/payment when it passed UAT; the accidental merge is still local.
    app.git("push", "-q", "--no-verify", "origin", f"{s['P2']}:refs/heads/feature/payment")
    app.git("fetch", "-q", "origin")
    app.git("branch", "-q", "--set-upstream-to=origin/feature/payment", "feature/payment")


def entry(eid, fid, version, branch, sha, status, ts, approver, prs, comments=None, supersedes=None):
    e = {"entry_id": eid, "feature_id": fid, "version": version, "branch": branch, "commit_sha": sha,
         "status": status,
         "approver": {"id": approver, "name": approver.replace(".", " ").title(), "role": "UAT Lead"},
         "timestamp": ts, "environment": "uat", "pull_requests": prs,
         "evidence": [{"type": "test-report", "uri": f"https://evidence.example.com/uat/{eid}"}]}
    if comments:
        e["comments"] = comments
    if supersedes:
        e["supersedes"] = supersedes
    return e


def registry(entries: list[dict]) -> dict:
    return {"schema_version": "1.0", "registry_id": "UAT-REGISTRY-DEMO",
            "updated_at": "2026-11-29T09:00:00Z", "entries": entries}


def manifest(approved: list[dict], rejected: list[dict], release_branch: str = f"release/{RELEASE_ID}") -> dict:
    return {"schema_version": "1.0", "release_id": RELEASE_ID, "title": "December payments release",
            "target_environment": "production", "base_branch": "main", "release_branch": release_branch,
            "integration_branches": ["test"], "change_ticket": "CHG-20261201",
            "created_by": "release.manager", "created_at": "2026-11-29T10:00:00Z",
            "approved_features": approved, "rejected_features": rejected}


REPORTING_REJ = {"id": "REPORTING", "version": "1.1.0", "branch": "feature/reporting", "reason": "Failed UAT (DEF-881)"}


def write_data(data: Path, s: dict[str, str]) -> None:
    data.mkdir(parents=True)
    PAYMENT = {"id": "PAYMENT", "version": "2.3.0", "branch": "feature/payment", "commit_sha": s["P2"],
               "pull_requests": [101]}
    CUSTOMER = {"id": "CUSTOMER", "version": "1.8.0", "branch": "feature/customer", "commit_sha": s["C1"],
                "pull_requests": [102]}
    base = [
        entry("UAT-0001", "PAYMENT", "2.3.0", "feature/payment", s["P2"], "PASSED",
              "2026-11-20T10:00:00Z", "uat.lead.a", [101]),
        entry("UAT-0002", "CUSTOMER", "1.8.0", "feature/customer", s["C1"], "PASSED",
              "2026-11-21T10:00:00Z", "uat.lead.b", [102]),
        entry("UAT-0003", "REPORTING", "1.1.0", "feature/reporting", s["R2"], "FAILED",
              "2026-11-22T10:00:00Z", "uat.lead.a", [103], comments="Export totals incorrect (DEF-881)"),
    ]

    def dump_yaml(name, obj):
        (data / name).write_text(yaml.safe_dump(obj, sort_keys=False), encoding="utf-8")

    def dump_json(name, obj):
        (data / name).write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")

    # Happy path
    dump_yaml("release-manifest.yaml", manifest([PAYMENT, CUSTOMER], [REPORTING_REJ]))
    dump_json("uat-registry.json", registry(base))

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
    edited[2]["status"] = "PASSED"
    edited[2].pop("comments", None)
    dump_json("uat-registry-history-edited.json", registry(edited))

    # Scenario C: UAT (wrongly) approves the reverted branch tip as PAYMENT 2.4.0
    dump_json("uat-registry-scenario-c.json", registry(base + [
        entry("UAT-0004", "PAYMENT", "2.4.0", "feature/payment-reverted", s["reverted"], "PASSED",
              "2026-11-27T10:00:00Z", "uat.lead.b", [105])]))
    dump_yaml("manifest-scenario-c.yaml", manifest(
        [{"id": "PAYMENT", "version": "2.4.0", "branch": "feature/payment-reverted", "commit_sha": s["reverted"],
          "pull_requests": [105]}, CUSTOMER],
        [REPORTING_REJ], release_branch=f"release/{RELEASE_ID}-C"))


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
    (root / "data" / "commit-map.json").write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")
    (root / "audit").mkdir()
    (root / "tools").mkdir()
    for helper in ("explain_report.py", "tamper_audit.py"):
        shutil.copy2(GOV_ROOT / "demo" / helper, root / "tools" / helper)
    print(f"Demo environment ready: {root}")
    for k in ("P2", "C1", "R2", "M_bad", "P3", "reverted", "release_good", "release_bad", "production"):
        print(f"  {k:<13} {s[k][:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
