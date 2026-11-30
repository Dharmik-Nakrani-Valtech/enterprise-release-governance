#!/usr/bin/env python3
"""Traceability Engine.

Builds the chain, per approved feature:

    Production Commit -> Release -> Feature -> Pull Request -> UAT Approval -> Approver -> Deployment

Every link must be present and consistent, otherwise the run fails (exit 1) and the
production gate blocks.

Usage:
    python scripts/build_traceability.py --repo . --production-ref <sha|ref> \
        [--release-ref origin/release/RP-2026-12-01] \
        [--deployment-id 12345 --deployment-environment production --deployed-by alice \
         --deployment-url https://...] [--pre-deployment] \
        [--github-repository org/repo]   # online PR verification via GITHUB_TOKEN (read-only)
        --output audit/out/traceability.json

Offline mode (default when no token): PR numbers come from the manifest/registry and are
marked verification="offline". Online mode confirms each PR is merged and contains the
UAT-approved commit.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    DEFAULT_MANIFEST, DEFAULT_REGISTRY, EXIT_AUDIT_FAILURE, EXIT_OK, EXIT_USAGE_OR_INFRA,
    EXIT_VALIDATION_FAILED, AuditError, AuditLogger, GitRepo, GovernanceError, annotate, current_actor,
    iso, ref_candidates, run_context, utc_now, write_json, write_step_summary,
)
from validate_manifest import load_and_validate_manifest  # noqa: E402
from validate_uat_registry import PASSED, effective_entry, load_and_validate_registry  # noqa: E402


class GitHubClient:
    """Minimal read-only GitHub (Enterprise) REST client. The token is never logged."""

    def __init__(self, repository: str, token: str, api_url: str) -> None:
        self.repository = repository
        self._token = token
        self.api_url = api_url.rstrip("/")

    def get(self, path: str) -> Any:
        request = urllib.request.Request(f"{self.api_url}/repos/{self.repository}{path}", headers={
            "Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "release-governance-traceability"})
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - fixed https API URL
            return json.loads(response.read().decode("utf-8"))

    def pulls_for_commit(self, sha: str) -> list[dict[str, Any]]:
        return self.get(f"/commits/{sha}/pulls")

    def pull(self, number: int) -> dict[str, Any]:
        return self.get(f"/pulls/{number}")


def _pr_links(feature: dict[str, Any], entry: dict[str, Any], client: GitHubClient | None,
              repo: GitRepo) -> tuple[list[dict[str, Any]], list[str]]:
    problems: list[str] = []
    numbers = sorted(set(feature.get("pull_requests", [])) | set(entry.get("pull_requests", [])))
    links: list[dict[str, Any]] = []
    if client is None:
        return [{"number": n, "verification": "offline"} for n in numbers], problems
    try:
        discovered = {p["number"]: p for p in client.pulls_for_commit(entry["commit_sha"])}
        for number in sorted(set(numbers) | set(discovered)):
            pr = discovered.get(number) or client.pull(number)
            merged = bool(pr.get("merged_at"))
            merge_sha = pr.get("merge_commit_sha")
            contains = bool(merge_sha) and repo.commit_exists(merge_sha) and \
                repo.is_ancestor(entry["commit_sha"], merge_sha)
            links.append({"number": number, "title": pr.get("title"), "author": (pr.get("user") or {}).get("login"),
                          "base": (pr.get("base") or {}).get("ref"), "head": (pr.get("head") or {}).get("ref"),
                          "merged": merged, "merged_at": pr.get("merged_at"), "url": pr.get("html_url"),
                          "contains_approved_commit": contains, "verification": "online"})
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as exc:
        problems.append(f"GitHub API lookup failed: {exc.__class__.__name__}")
    return links, problems


def build_traceability(manifest_path: Path, registry_path: Path, repo: GitRepo, production_ref: str, *,
                       release_ref: str | None = None, deployment: dict[str, Any] | None = None,
                       pre_deployment: bool = False, client: GitHubClient | None = None) -> dict[str, Any]:
    errors: list[str] = []
    m_result, manifest = load_and_validate_manifest(manifest_path)
    r_result, registry = load_and_validate_registry(registry_path)
    errors += [f"MANIFEST/{e}" for e in m_result.errors] + [f"REGISTRY/{e}" for e in r_result.errors]
    report: dict[str, Any] = {"report_type": "release-traceability", "generated_at": iso(utc_now()),
                              "generated_by": current_actor(), "context": run_context(), "chains": []}
    if manifest is None or registry is None:
        report.update(valid=False, errors=errors)
        return report

    production_sha = repo.resolve(production_ref)
    if not production_sha:
        errors.append(f"PRODUCTION_COMMIT: '{production_ref}' cannot be resolved")
    release_ref = release_ref or repo.resolve_first(ref_candidates(manifest["release_branch"]))[0]
    release_sha = repo.resolve(release_ref) if release_ref else None
    release_link = {"release_id": manifest["release_id"], "release_branch": manifest["release_branch"],
                    "release_sha": release_sha, "change_ticket": manifest.get("change_ticket"),
                    "created_by": manifest.get("created_by")}
    if production_sha and release_sha:
        release_link["contained_in_production"] = repo.is_ancestor(release_sha, production_sha)
        if not release_link["contained_in_production"]:
            errors.append(f"RELEASE: release tip {release_sha[:12]} is not contained in production commit")
    elif production_sha:
        release_link["contained_in_production"] = None
        if not pre_deployment:
            errors.append("RELEASE: release branch not resolvable - cannot link production commit to release")

    deployment = deployment or {}
    if not deployment.get("id"):
        if pre_deployment:
            deployment = {**deployment, "status": "PENDING"}
        else:
            errors.append("DEPLOYMENT: no deployment record supplied")

    for feature in manifest["approved_features"]:
        fid = feature["id"]
        entry = effective_entry(registry, fid, feature.get("version")) if feature.get("version") \
            else effective_entry(registry, fid)
        chain: dict[str, Any] = {"production_commit": production_sha, "release": release_link,
                                 "feature": {"id": fid, "version": feature.get("version")}, "complete": False}
        missing: list[str] = []
        if not entry:
            missing.append("uat_approval")
        else:
            chain["feature"].update(version=entry.get("version"), branch=entry.get("branch"),
                                    approved_commit=entry.get("commit_sha"))
            if production_sha and repo.commit_exists(entry["commit_sha"]):
                chain["feature"]["in_production"] = repo.is_ancestor(entry["commit_sha"], production_sha)
            else:
                chain["feature"]["in_production"] = False
            if not chain["feature"]["in_production"]:
                missing.append("feature_in_production_commit")
            prs, problems = _pr_links(feature, entry, client, repo)
            chain["pull_requests"] = prs
            errors.extend(f"{fid}: {p}" for p in problems)
            if not prs:
                missing.append("pull_request")
            elif client and not any(p.get("merged") and p.get("contains_approved_commit") for p in prs):
                missing.append("merged_pull_request_containing_approved_commit")
            chain["uat_approval"] = {"entry_id": entry.get("entry_id"), "status": entry.get("status"),
                                     "timestamp": entry.get("timestamp"), "evidence": entry.get("evidence", []),
                                     "work_items": entry.get("work_items", [])}
            if entry.get("status") != PASSED:
                missing.append("passed_uat_approval")
            chain["approver"] = entry.get("approver")
            if not (entry.get("approver") or {}).get("id"):
                missing.append("approver")
        chain["deployment"] = deployment
        if not pre_deployment and not deployment.get("id"):
            missing.append("deployment")
        chain["missing_links"] = missing
        chain["complete"] = not missing
        if missing:
            errors.append(f"TRACEABILITY: {fid} chain incomplete - missing {missing}")
        report["chains"].append(chain)

    report.update(release_id=manifest["release_id"], production_commit=production_sha,
                  pre_deployment=pre_deployment, valid=not errors, errors=errors)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--production-ref", required=True)
    parser.add_argument("--release-ref")
    parser.add_argument("--deployment-id")
    parser.add_argument("--deployment-environment", default="production")
    parser.add_argument("--deployed-by")
    parser.add_argument("--deployment-url")
    parser.add_argument("--pre-deployment", action="store_true", help="deployment link may be pending")
    parser.add_argument("--github-repository", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--audit-file", type=Path)
    parser.add_argument("--audit-required", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    repo = GitRepo(args.repo)
    if not repo.is_repository():
        annotate("error", f"{args.repo} is not a git repository")
        return EXIT_USAGE_OR_INFRA
    token = os.environ.get("GITHUB_TOKEN")
    client = None
    if token and args.github_repository and not args.offline:
        client = GitHubClient(args.github_repository, token,
                              os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    deployment = None
    if args.deployment_id:
        deployment = {"id": args.deployment_id, "environment": args.deployment_environment,
                      "deployed_by": args.deployed_by or current_actor(), "url": args.deployment_url,
                      "recorded_at": iso(utc_now()), "status": "DEPLOYED"}
    try:
        report = build_traceability(args.manifest, args.registry, repo, args.production_ref,
                                    release_ref=args.release_ref, deployment=deployment,
                                    pre_deployment=args.pre_deployment, client=client)
        audit = AuditLogger(args.audit_file, required=args.audit_required, source="build_traceability")
        for chain in report["chains"]:
            approver = (chain.get("approver") or {}).get("id")
            audit.log("TRACEABILITY_CHAIN", "COMPLETE" if chain["complete"] else "FAILED",
                      release=report.get("release_id"), feature=chain["feature"]["id"],
                      version=chain["feature"].get("version"),
                      approval={"entry_id": (chain.get("uat_approval") or {}).get("entry_id"), "approver": approver},
                      details={"missing_links": chain["missing_links"], "production_commit": chain["production_commit"]})
    except AuditError as exc:
        annotate("error", f"AUDIT FAILURE: {exc}")
        return EXIT_AUDIT_FAILURE
    except GovernanceError as exc:
        annotate("error", f"traceability could not run: {exc}")
        return EXIT_USAGE_OR_INFRA

    if args.output:
        write_json(args.output, report)
    for error in report["errors"]:
        annotate("error", error)
    rows = "\n".join(f"| {c['feature']['id']} | {c['feature'].get('version')} | "
                     f"{(c.get('approver') or {}).get('id', '-')} | {'✅' if c['complete'] else '⛔ ' + ', '.join(c['missing_links'])} |"
                     for c in report["chains"])
    write_step_summary(f"## Traceability {report.get('release_id')}\n| Feature | Version | Approver | Chain |\n|---|---|---|---|\n{rows}")
    print(f"Traceability {report.get('release_id')}: {'COMPLETE' if report['valid'] else 'FAILED'}")
    return EXIT_OK if report["valid"] else EXIT_VALIDATION_FAILED


if __name__ == "__main__":
    sys.exit(main())
