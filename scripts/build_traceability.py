#!/usr/bin/env python3
"""Traceability Engine.

Two views of the same chain, both required to be complete:

  per production commit (bottom-up, Task 6) - EVERY commit the release adds to production:

    Production Commit -> Release -> Feature -> Pull Request -> UAT Approval -> Approver

    class FEATURE        reachable from the UAT-approved SHA of an approved feature
    class RELEASE_MERGE  merge commit assembling the release (or merging it to main); every parent traced or on base
    class GOVERNANCE     non-merge commit changing only the governance data files (manifest, registry, approvers)
    class UNTRACEABLE    anything else -> error: a production change without a feature, PR, UAT approval or approver

  per approved feature (top-down): each approved feature reaches production, with PR, PASSED UAT, an
  authorised approver (--approvers) and, after deployment, the deployment record.

Every link must be present and consistent, otherwise the run fails (exit 1) and the production gate blocks.

Usage:
    python scripts/build_traceability.py --repo . --production-ref <sha|ref> [--base-ref <sha|ref>] \
        [--release-ref origin/RP-2026-12-01] [--approvers release-data/uat-approvers.json] \
        [--deployment-id 12345 --deployment-environment production --deployed-by alice \
         --deployment-url https://...] [--pre-deployment] \
        [--github-repository org/repo]   # online PR verification via GITHUB_TOKEN (read-only)
        [--commit <sha>]                 # print the chain of one production commit
        --output audit/out/traceability.json [--report-dir audit/out/traceability]

--base-ref is the production state BEFORE this release (the PR base, or the push "before"). Without it:
the first parent when the production commit merges the release, else the manifest base branch.
--report-dir writes traceability.json, traceability.md (for auditors) and traceability-commits.csv.

Offline mode (default when no token): PR numbers come from the manifest/registry and are
marked verification="offline". Online mode confirms each PR is merged and contains the
UAT-approved commit. In GitHub Actions GITHUB_REPOSITORY is set, so passing GITHUB_TOKEN enables it.
"""
from __future__ import annotations

import argparse
import csv
import io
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
from validate_uat_registry import (  # noqa: E402
    PASSED, approver_problem, effective_entry, load_and_validate_registry, load_approvers,
)

GOVERNANCE_FILES = ("release-data/release-manifest.yaml", "release-data/uat-registry.json",
                    "release-data/uat-approvers.json")
COMMIT_CLASSES = ("FEATURE", "RELEASE_MERGE", "GOVERNANCE", "UNTRACEABLE")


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
                       pre_deployment: bool = False, client: GitHubClient | None = None,
                       base_ref: str | None = None, approvers_path: Path | None = None) -> dict[str, Any]:
    errors: list[str] = []
    approvers = None
    if approvers_path is not None:
        a_result, approvers = load_approvers(Path(approvers_path))
        errors += [f"APPROVERS/{e}" for e in a_result.errors]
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
            declared = feature.get("approval") or {}
            chain["uat_approval"]["manifest_approval"] = declared or None
            if declared and declared.get("uat_entry_id") != entry.get("entry_id"):
                missing.append("uat_approval_matching_manifest")
            approver = dict(entry.get("approver") or {})
            if not approver.get("id"):
                missing.append("approver")
            elif approvers is not None:
                problem = approver_problem(approvers, approver["id"], fid, require_active=False)
                approver["authorised"] = problem is None
                if problem:
                    approver["problem"] = problem
                    missing.append("authorised_approver")
            chain["approver"] = approver
        chain["deployment"] = deployment
        if not pre_deployment and not deployment.get("id"):
            missing.append("deployment")
        chain["missing_links"] = missing
        chain["complete"] = not missing
        if missing:
            errors.append(f"TRACEABILITY: {fid} chain incomplete - missing {missing}")
        report["chains"].append(chain)

    base_sha = _resolve_base(repo, base_ref, production_sha, release_sha, manifest)
    if production_sha and not base_sha:
        errors.append(f"BASE: base ref '{base_ref or manifest['base_branch']}' cannot be resolved")
    commits = []
    if production_sha and base_sha:
        commits = commit_chains(repo, production_sha, base_sha, release_link, report["chains"])
        untraceable = [c for c in commits if c["class"] == "UNTRACEABLE"]
        if untraceable:
            errors.append(f"UNTRACEABLE_COMMITS: {len(untraceable)} production commit(s) have no feature, PR, UAT "
                          f"approval or approver: {', '.join(c['commit'][:12] for c in untraceable[:10])}")
        broken = [c for c in commits if c["class"] == "FEATURE" and not c["complete"]]
        if broken:
            errors.append(f"TRACEABILITY: {len(broken)} feature commit(s) belong to an incomplete feature chain")
    report["commits"] = commits
    report["summary"] = {
        "base_commit": base_sha,
        "production_commits": len(commits),
        **{k.lower(): sum(1 for c in commits if c["class"] == k) for k in COMMIT_CLASSES},
        "features": len(report["chains"]),
        "complete_feature_chains": sum(1 for c in report["chains"] if c["complete"]),
    }
    report.update(release_id=manifest["release_id"], production_commit=production_sha,
                  pre_deployment=pre_deployment, valid=not errors, errors=errors)
    return report


def _resolve_base(repo: GitRepo, base_ref: str | None, production_sha: str | None, release_sha: str | None,
                  manifest: dict[str, Any]) -> str | None:
    if base_ref:
        return repo.resolve(base_ref)
    if production_sha:
        parents = repo.parents(production_sha)
        # After deployment the production commit is the merge of the release into main: trace what it added.
        if len(parents) > 1 and release_sha and any(repo.is_ancestor(release_sha, p) for p in parents[1:]):
            return parents[0]
    return repo.resolve_first(ref_candidates(manifest["base_branch"]))[0]


def commit_chains(repo: GitRepo, production_sha: str, base_sha: str, release_link: dict[str, Any],
                  feature_chains: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One chain per commit production gains over base: Commit -> Release -> Feature -> PR -> UAT -> Approver."""
    commits = repo.rev_list([production_sha], [base_sha])
    by_feature: dict[str, set[str]] = {}
    for chain in feature_chains:
        approved = chain["feature"].get("approved_commit")
        if approved and repo.commit_exists(approved):
            by_feature[chain["feature"]["id"]] = set(repo.rev_list([approved], [base_sha]))
    feature_of = {c["feature"]["id"]: c for c in feature_chains}
    info = repo.commit_info(commits)
    in_scope = set(commits)
    release = {k: release_link.get(k) for k in ("release_id", "release_branch", "release_sha", "change_ticket")}
    rows = []
    for sha in sorted(commits):
        features = sorted(f for f, s in by_feature.items() if sha in s)
        parents = repo.parents(sha)
        row: dict[str, Any] = {"commit": sha, "subject": info.get(sha, {}).get("subject", ""),
                               "author": info.get(sha, {}).get("author", ""), "date": info.get(sha, {}).get("date"),
                               "release": release}
        if features:
            row["class"] = "FEATURE"
            row["features"] = []
            for fid in features:
                chain = feature_of[fid]
                row["features"].append({
                    "id": fid, "version": chain["feature"].get("version"), "branch": chain["feature"].get("branch"),
                    "approved_commit": chain["feature"].get("approved_commit"),
                    "pull_requests": [p.get("number") for p in chain.get("pull_requests", [])],
                    "uat_entry_id": (chain.get("uat_approval") or {}).get("entry_id"),
                    "uat_status": (chain.get("uat_approval") or {}).get("status"),
                    "approved_at": (chain.get("uat_approval") or {}).get("timestamp"),
                    "approver": (chain.get("approver") or {}).get("id"),
                    "approver_authorised": (chain.get("approver") or {}).get("authorised"),
                    "chain_complete": chain["complete"]})
            row["complete"] = all(f["chain_complete"] for f in row["features"])
        elif len(parents) > 1 and all(p in in_scope or repo.is_ancestor(p, base_sha) for p in parents):
            row["class"], row["complete"] = "RELEASE_MERGE", True
        elif len(parents) == 1 and (paths := repo.changed_paths(sha)) and all(p in GOVERNANCE_FILES for p in paths):
            row["class"], row["complete"] = "GOVERNANCE", True
        else:
            row["class"], row["complete"] = "UNTRACEABLE", False
        rows.append(row)
    return rows


def trace_one(report: dict[str, Any], sha: str) -> dict[str, Any] | None:
    for row in report.get("commits", []):
        if row["commit"] == sha:
            return row
    return None


# ---- reports -------------------------------------------------------------------------------
CSV_COLUMNS = ("production_commit", "commit", "subject", "author", "class", "release_id", "release_branch",
               "change_ticket", "feature", "version", "pull_requests", "uat_entry_id", "uat_status", "approved_at",
               "approver", "approver_authorised", "complete")


def _csv_safe(value: Any) -> str:
    text = "" if value is None else str(value)
    # Commit subjects are user-controlled: stop spreadsheet formula injection.
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def render_csv(report: dict[str, Any]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for row in report.get("commits", []):
        base = {"production_commit": report.get("production_commit"), "commit": row["commit"],
                "subject": row["subject"], "author": row["author"], "class": row["class"],
                "release_id": row["release"].get("release_id"), "release_branch": row["release"].get("release_branch"),
                "change_ticket": row["release"].get("change_ticket"), "complete": row["complete"]}
        for feature in row.get("features") or [{}]:
            values = {**base, "feature": feature.get("id"), "version": feature.get("version"),
                      "pull_requests": " ".join(f"#{n}" for n in feature.get("pull_requests") or []),
                      "uat_entry_id": feature.get("uat_entry_id"), "uat_status": feature.get("uat_status"),
                      "approved_at": feature.get("approved_at"), "approver": feature.get("approver"),
                      "approver_authorised": feature.get("approver_authorised")}
            writer.writerow([_csv_safe(values.get(c)) for c in CSV_COLUMNS])
    return out.getvalue()


def _md(value: Any) -> str:
    return ("-" if value in (None, "", []) else str(value)).replace("|", "\\|").replace("\n", " ")


def render_markdown(report: dict[str, Any]) -> str:
    s = report.get("summary", {})
    status = "COMPLETE" if report.get("valid") else "FAILED"
    lines = [f"# Traceability report - {_md(report.get('release_id'))}", "",
             f"- Status: **{status}**",
             f"- Production commit: `{_md(report.get('production_commit'))}` (base `{_md(s.get('base_commit'))}`)",
             f"- Generated: {_md(report.get('generated_at'))} by {_md(report.get('generated_by'))}"
             + (" (pre-deployment)" if report.get("pre_deployment") else ""),
             f"- Commits: {s.get('production_commits', 0)} = feature {s.get('feature', 0)} + release merge "
             f"{s.get('release_merge', 0)} + governance {s.get('governance', 0)} + **untraceable {s.get('untraceable', 0)}**",
             "", "## Feature chains", "",
             "| Feature | Version | In production | PR | UAT entry | Status | Approved at | Approver | Authorised | Deployment | Chain |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for c in report.get("chains", []):
        ua, ap = c.get("uat_approval") or {}, c.get("approver") or {}
        prs = " ".join(f"#{p.get('number')} ({p.get('verification')})" for p in c.get("pull_requests", []))
        lines.append("| " + " | ".join(_md(v) for v in (
            c["feature"]["id"], c["feature"].get("version"), c["feature"].get("in_production"), prs,
            ua.get("entry_id"), ua.get("status"), ua.get("timestamp"), ap.get("id"), ap.get("authorised"),
            (c.get("deployment") or {}).get("id") or (c.get("deployment") or {}).get("status"),
            "complete" if c["complete"] else "MISSING " + ", ".join(c["missing_links"]))) + " |")
    lines += ["", "## Production commits", "",
              "| Commit | Subject | Class | Release | Feature | PR | UAT entry | Approver |", "|---|---|---|---|---|---|---|---|"]
    for row in report.get("commits", []):
        feats = row.get("features") or [{}]
        lines.append("| " + " | ".join(_md(v) for v in (
            f"`{row['commit'][:12]}`", row["subject"], row["class"], row["release"].get("release_id"),
            ", ".join(f.get("id") or "-" for f in feats),
            " ".join(f"#{n}" for f in feats for n in f.get("pull_requests") or []),
            ", ".join(f.get("uat_entry_id") or "-" for f in feats), ", ".join(f.get("approver") or "-" for f in feats))) + " |")
    if report.get("errors"):
        lines += ["", "## Errors", ""] + [f"- {_md(e)}" for e in report["errors"]]
    return "\n".join(lines) + "\n"


def write_reports(report: dict[str, Any], directory: Path) -> list[Path]:
    directory = Path(directory)
    write_json(directory / "traceability.json", report)
    paths = [directory / "traceability.json"]
    for name, text in (("traceability.md", render_markdown(report)), ("traceability-commits.csv", render_csv(report))):
        target = directory / name
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(target)
        paths.append(target)
    return paths


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--production-ref", required=True)
    parser.add_argument("--release-ref")
    parser.add_argument("--base-ref", help="production state before this release (default: see above)")
    parser.add_argument("--approvers", type=Path, help="approver allow-list: the approver link must be authorised")
    parser.add_argument("--commit", help="print the chain of this production commit (exit 1 if not traceable)")
    parser.add_argument("--report-dir", type=Path, help="write traceability.json, .md and -commits.csv here")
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
                                    pre_deployment=args.pre_deployment, client=client,
                                    base_ref=args.base_ref, approvers_path=args.approvers)
        audit = AuditLogger(args.audit_file, required=args.audit_required, source="build_traceability")
        for chain in report["chains"]:
            approver = (chain.get("approver") or {}).get("id")
            audit.log("TRACEABILITY_CHAIN", "COMPLETE" if chain["complete"] else "FAILED",
                      release=report.get("release_id"), feature=chain["feature"]["id"],
                      version=chain["feature"].get("version"),
                      approval={"entry_id": (chain.get("uat_approval") or {}).get("entry_id"), "approver": approver},
                      details={"missing_links": chain["missing_links"], "production_commit": chain["production_commit"]})
        audit.log("TRACEABILITY_COMMITS", "COMPLETE" if report["valid"] else "FAILED", release=report.get("release_id"),
                  details={"production_commit": report.get("production_commit"), "summary": report.get("summary"),
                           "untraceable": [c["commit"] for c in report.get("commits", []) if c["class"] == "UNTRACEABLE"]})
    except AuditError as exc:
        annotate("error", f"AUDIT FAILURE: {exc}")
        return EXIT_AUDIT_FAILURE
    except GovernanceError as exc:
        annotate("error", f"traceability could not run: {exc}")
        return EXIT_USAGE_OR_INFRA

    if args.output:
        write_json(args.output, report)
    if args.report_dir:
        write_reports(report, args.report_dir)
    if args.commit:
        sha = repo.resolve(args.commit)
        row = trace_one(report, sha) if sha else None
        print(json.dumps(row or {"commit": args.commit, "error": "not a commit of this production release"}, indent=2))
        return EXIT_OK if row and row["complete"] else EXIT_VALIDATION_FAILED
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
