#!/usr/bin/env python3
"""Independent re-verification of a release proof certificate.

verify_release_contents.py produces a certificate: every commit of the release with the set that justifies
it. This script re-checks that certificate WITHOUT using the classification code that produced it - only
git primitives and the SHAs recorded in the certificate. A release manager or auditor can run it on any
full clone, with no hooks, no GitHub access and no UAT registry:

    python scripts/verify_release_certificate.py --repo . \
        --certificate audit/out/production-gate-validation.json --expect-release-ref origin/RP-2026-12-01

Checks (each failure is an error code; exit 1 if any):

    CERT_FORMAT            certificate missing, wrong version, or fields missing
    CERT_TAMPERED          certificate_digest does not match the certificate content
    CERT_NOT_PROVEN        the producing run did not prove the equation (holds = false)
    CERT_SHALLOW           shallow clone - the history cannot be enumerated
    CERT_UNKNOWN_COMMIT    base, release, approved, rejected or integration SHA not in the repository
    CERT_STALE             --expect-release-ref no longer points at the certified release commit
    CERT_COVERAGE          certified entries != rev-list(release) - base (a commit missing or invented)
    CERT_DIGEST            release_digest does not match the recomputed commit set
    CERT_VIOLATION         an entry carries a violation class (REJECTED / TEST_ARTIFACT / UNATTRIBUTED) or a flag
    CERT_INCOMPLETE        an approved SHA is not contained in the release             (rule 1)
    CERT_APPROVED_CLAIM    an APPROVED entry is not reachable from the approved SHA it names
    CERT_GOVERNANCE_CLAIM  a GOVERNANCE entry is a merge or touches a file outside the governance files
    CERT_ASSEMBLY_CLAIM    an ASSEMBLY_MERGE entry is not a merge, has a parent outside the certified set and
                           the base, or adds content beyond its parents                       (rule 9)
    CERT_REJECTED_PRESENT  release contains a commit owned only by a rejected SHA               (rule 2)
    CERT_TEST_PRESENT      release contains a merge or a direct commit of an integration branch (rule 3)

Not re-checked here (re-run validate_release.py for these): contamination of an approved feature through a
first-parent chain (rule 4), cherry-pick patch-ids (rule 6), shared-branch merges recognised by message
(rule 7), Stage deployment (rule 8), and everything about the manifest and UAT registry.
Exit codes: 0 certificate verified, 1 verification failed, 2 usage or infrastructure error.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    EXIT_OK, EXIT_USAGE_OR_INFRA, EXIT_VALIDATION_FAILED, AuditLogger, GitRepo, GovernanceError,
    ValidationResult, annotate, canonical_json, sha256_text, write_json,
)

SUPPORTED_VERSIONS = (1,)
ACCEPTED = {"APPROVED", "ASSEMBLY_MERGE", "GOVERNANCE"}
REQUIRED = ("certificate_version", "holds", "base_sha", "release_sha", "approved", "rejected", "integration",
            "governance_files", "release_digest", "entries", "certificate_digest")
MAX_LISTED = 10


def extract_certificate(document: dict[str, Any]) -> dict[str, Any] | None:
    """Accept a bare certificate, a verify_release_contents report or a validate_release report."""
    if "entries" in document and "certificate_version" in document:
        return document
    if isinstance(document.get("certificate"), dict):
        return document["certificate"]
    verification = document.get("verification")
    if isinstance(verification, dict) and isinstance(verification.get("certificate"), dict):
        return verification["certificate"]
    return None


def _short(shas) -> str:
    items = sorted(shas)
    text = ", ".join(s[:12] for s in items[:MAX_LISTED])
    return text + (f" (+{len(items) - MAX_LISTED} more)" if len(items) > MAX_LISTED else "")


def verify_certificate(repo: GitRepo, certificate: dict[str, Any] | None, *,
                       expect_release_ref: str | None = None) -> dict[str, Any]:
    result = ValidationResult()
    report: dict[str, Any] = {"checks": {}}

    def check(name: str, ok: bool) -> None:
        report["checks"][name] = "PASS" if ok else "FAIL"

    if not isinstance(certificate, dict):
        result.error("CERT_FORMAT: no certificate found in the input")
        return _finish(report, result)
    missing = [k for k in REQUIRED if k not in certificate]
    if missing or certificate.get("certificate_version") not in SUPPORTED_VERSIONS:
        result.error(f"CERT_FORMAT: unsupported version or missing fields {missing}")
        return _finish(report, result)

    recomputed = sha256_text(canonical_json({k: v for k, v in certificate.items() if k != "certificate_digest"}))
    check("integrity", recomputed == certificate["certificate_digest"])
    if recomputed != certificate["certificate_digest"]:
        result.error("CERT_TAMPERED: certificate content does not match its certificate_digest")
    check("proven", certificate["holds"] is True)
    if certificate["holds"] is not True:
        result.error("CERT_NOT_PROVEN: the producing run did not prove the release equation")

    if repo.is_shallow():
        result.error("CERT_SHALLOW: shallow clone - full history is required (git fetch --unshallow)")
        return _finish(report, result)

    base, release = certificate["base_sha"], certificate["release_sha"]
    approved = {a["feature_id"]: a["commit_sha"] for a in certificate["approved"]}
    rejected_tips = sorted({s for tips in certificate["rejected"].values() for s in tips})
    integration_tips = sorted(set(certificate["integration"].values()))
    governance_files = set(certificate["governance_files"])
    unknown = [s for s in [base, release, *approved.values(), *rejected_tips, *integration_tips]
               if not repo.commit_exists(s)]
    if unknown:
        result.error(f"CERT_UNKNOWN_COMMIT: {_short(set(unknown))} not in this repository (fetch all branches)")
        return _finish(report, result)
    report.update(base_sha=base, release_sha=release)

    if expect_release_ref is not None:
        current = repo.resolve(expect_release_ref)
        check("current", current == release)
        if current != release:
            result.error(f"CERT_STALE: {expect_release_ref} is {str(current)[:12]}, certificate covers {release[:12]}")

    # ---- coverage: the certificate lists exactly the commits of the release ------------------
    release_commits = set(repo.rev_list([release], [base]))
    entries = {e["sha"]: e for e in certificate["entries"]}
    missing_entries, invented = release_commits - set(entries), set(entries) - release_commits
    check("coverage", not missing_entries and not invented and len(entries) == len(certificate["entries"]))
    if missing_entries:
        result.error(f"CERT_COVERAGE: {len(missing_entries)} release commit(s) not in the certificate: "
                     f"{_short(missing_entries)}")
    if invented:
        result.error(f"CERT_COVERAGE: {len(invented)} certified commit(s) not in the release: {_short(invented)}")
    if len(entries) != len(certificate["entries"]):
        result.error("CERT_COVERAGE: duplicate entries")
    digest = sha256_text("\n".join(sorted(release_commits)))
    check("digest", digest == certificate["release_digest"])
    if digest != certificate["release_digest"]:
        result.error("CERT_DIGEST: release_digest does not match the release commit set")

    # ---- every entry is an accepted class, and its claim holds in git ------------------------
    violations = sorted(s for s, e in entries.items() if e.get("class") not in ACCEPTED or e.get("flags"))
    check("classes", not violations)
    if violations:
        result.error(f"CERT_VIOLATION: {len(violations)} entr(y/ies) with a violation class or flag: {_short(violations)}")

    approved_sets = {f: set(repo.rev_list([sha], [base])) for f, sha in approved.items()}
    not_included = sorted(f for f, sha in approved.items() if not repo.is_ancestor(sha, release))
    check("completeness", not not_included)
    if not_included:
        result.error(f"CERT_INCOMPLETE: approved SHA of {not_included} not contained in the release")

    bad_approved, bad_governance, bad_assembly = set(), set(), set()
    certified = set(entries) & release_commits
    for sha in sorted(certified):
        entry = entries[sha]
        cls = entry.get("class")
        if cls == "APPROVED":
            features = entry.get("features") or []
            if not features or any(f not in approved_sets or sha not in approved_sets[f] for f in features):
                bad_approved.add(sha)
        elif cls == "GOVERNANCE":
            paths = repo.changed_paths(sha)
            if len(repo.parents(sha)) != 1 or not paths or not set(paths) <= governance_files:
                bad_governance.add(sha)
        elif cls == "ASSEMBLY_MERGE":
            parents = repo.parents(sha)
            if (len(parents) < 2
                    or any(p not in certified and not repo.is_ancestor(p, base) for p in parents)
                    or repo.merge_conflict_paths(sha)):
                bad_assembly.add(sha)
    for code, bad, name in (("CERT_APPROVED_CLAIM", bad_approved, "approved"),
                            ("CERT_GOVERNANCE_CLAIM", bad_governance, "governance"),
                            ("CERT_ASSEMBLY_CLAIM", bad_assembly, "assembly")):
        check(name, not bad)
        if bad:
            result.error(f"{code}: {len(bad)} entr(y/ies) whose claim does not hold in git: {_short(bad)}")

    # ---- exclusion, recomputed from the recorded tips ------------------------------------------
    approved_tips = sorted(set(approved.values()))
    rejected_only = set(repo.rev_list(rejected_tips, [base, *approved_tips])) if rejected_tips else set()
    hit = release_commits & rejected_only
    check("rejected_excluded", not hit)
    if hit:
        result.error(f"CERT_REJECTED_PRESENT: {len(hit)} commit(s) of a rejected SHA are in the release: {_short(hit)}")
    test_commits: set[str] = set()
    for tip in integration_tips:
        test_commits |= set(repo.rev_list([tip], [base], first_parent=True, merges_only=True))
        test_commits |= set(repo.rev_list([tip], [base, *approved_tips, *rejected_tips], first_parent=True,
                                          no_merges=True))
    hit = release_commits & test_commits
    check("test_excluded", not hit)
    if hit:
        result.error(f"CERT_TEST_PRESENT: {len(hit)} integration-branch commit(s) are in the release: {_short(hit)}")

    report["counts"] = {"release_commits": len(release_commits), "certified_entries": len(entries)}
    return _finish(report, result)


def _finish(report: dict[str, Any], result: ValidationResult) -> dict[str, Any]:
    report["verified"] = result.valid
    report["errors"] = result.errors
    report["warnings"] = result.warnings
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--certificate", type=Path, required=True,
                        help="certificate JSON, or a verify_release_contents / validate_release report")
    parser.add_argument("--expect-release-ref", help="fail if this ref no longer points at the certified commit")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--audit-file", type=Path)
    parser.add_argument("--audit-required", action="store_true")
    args = parser.parse_args(argv)

    repo = GitRepo(args.repo)
    if not repo.is_repository():
        annotate("error", f"{args.repo} is not a git repository")
        return EXIT_USAGE_OR_INFRA
    try:
        document = json.loads(args.certificate.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        annotate("error", f"cannot read certificate: {exc}")
        return EXIT_USAGE_OR_INFRA
    certificate = extract_certificate(document) if isinstance(document, dict) else None
    try:
        report = verify_certificate(repo, certificate, expect_release_ref=args.expect_release_ref)
    except GovernanceError as exc:
        annotate("error", f"Certificate verification aborted: {exc}")
        return EXIT_USAGE_OR_INFRA
    if args.audit_file or args.audit_required:
        audit = AuditLogger(args.audit_file, required=args.audit_required, source="verify_release_certificate")
        audit.log("RELEASE_CERTIFICATE_VERIFICATION", "PASSED" if report["verified"] else "FAILED",
                  details={"release_sha": report.get("release_sha"), "checks": report["checks"],
                           "certificate_digest": (certificate or {}).get("certificate_digest"),
                           "errors": report["errors"]})
    if args.output:
        write_json(args.output, report)
    for e in report["errors"]:
        annotate("error", e)
    print(json.dumps({"verified": report["verified"], "checks": report["checks"]}, indent=2))
    return EXIT_OK if report["verified"] else EXIT_VALIDATION_FAILED


if __name__ == "__main__":
    sys.exit(main())
