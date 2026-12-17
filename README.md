# Enterprise Release Governance

Centralised, hook-independent release governance for GitHub Enterprise. It ensures that
**only UAT-approved feature versions reach Production**, even after an accidental `test -> feature/*` merge.

```
Production Release = Approved Features − Rejected Features − Foreign Test Artifacts
```

The engine checks this equation over the commit graph for every release, on a fresh CI runner, as a
required status check. Git hooks are included only to warn developers earlier.

What the check does and does not cover: it works on commit identity (plus patch-ids for cherry-picks and the
default squash message). Content from `test`/`stage` that enters an approved feature under a *new* identity -
a squash with an edited message, or a custom-message merge followed by a reset of `test` - is not detected
today. Those cases are recorded as known gaps (expected-failure tests, acceptance row G1); see
[docs/governance-enhancements.md](docs/governance-enhancements.md#14-content-level-check-design) for the design
that closes them.

## Repository layout

| Path | Purpose |
|---|---|
| `release-data/release-manifest.yaml` | What a release contains (approved / rejected features) |
| `release-data/uat-registry.json` | Append-only UAT ledger bound to commit SHAs |
| `release-data/uat-approvers.json` | Who may record UAT decisions, per feature (owned by Security) |
| `schemas/` | JSON Schemas for both data files |
| `scripts/validate_manifest.py` | Manifest schema + semantic validation |
| `scripts/validate_uat_registry.py` | Registry validation, conflicts, append-only, segregation of duties |
| `scripts/validate_release.py` | **Release Validation Engine** (orchestrates everything, `--verify-git`) |
| `scripts/verify_release_contents.py` | **Release Verification Algorithm** (commit-set proof, patch-id check, per-commit proof certificate) |
| `scripts/verify_release_certificate.py` | Independent re-check of a release certificate from git alone ([design](docs/release-integrity-verification.md)) |
| `scripts/check_clone_state.py` | Is this clone consistent with the central repository? Stale refs, local-only data ([multi-repository support](docs/multi-repository-support.md)) |
| `scripts/detect_test_merge.py` | `test -> feature/*` detection (CI, branch policy, hook modes) |
| `scripts/create_audit_report.py` | Consolidates hash-chained audit events, verifies integrity |
| `scripts/build_traceability.py` | Production commit → release → feature → PR → UAT → approver → deployment, for every production commit; JSON/Markdown/CSV reports ([model](docs/traceability-model.md)) |
| `scripts/check_feature_records.py` | Two-repository reconciliation: what was deployed to Stage vs. what was recorded |
| `scripts/check_hooks.py` | Hook Reliability Framework: health check, registration verification, self-test (developer safety) |
| `scripts/governance_common.py` | Shared library: safe loaders, read-only `GitRepo`, `AuditLogger` |
| `.githooks/` | **Developer safety controls** (not governance controls): `pre-push`, `post-merge`, shared `_hook_audit.sh`, `hooks.lock.json` (expected versions and checksums) |
| `.github/workflows/` | PR, manifest, UAT, release validation, production gate, audit publishing |
| `.github/CODEOWNERS` | Ownership of governance-critical paths |
| `deploy/` | Deployment integration contract (`deploy.sh` is provided by the organisation) |
| `demo/` | `setup_demo.py` builds a throw-away demo (app + separate governance repo); `run_acceptance.py` records acceptance results |
| `tests/` | 247 tests, including real-git scenario tests A–D, multi-team, two-repository, repeat/interrupt |
| `docs/` | Architecture, workflows, branch protection, runbook, release process, security, failures; start with [how it works](docs/how-it-works.md) (client overview), the [slides](docs/Release-Governance-Overview.pptx) and the [demo guide](docs/demo-guide.md), the [code flow](docs/code-flow.md) (what runs when, what to edit by hand), the [release CI integration](docs/release-ci-integration.md) (confirmed flow, Databricks repository), then the [final proposal](docs/final-proposal.md) |
| `diagrams/` | Mermaid: architecture, release flow, traceability, deployment flow |

## 1. Implementation steps

1. **Bring the toolkit into the application repository** (the controls must run where the code lives).
   Copy `scripts/`, `schemas/`, `release-data/`, `.githooks/`, `tests/`, `.github/`, `requirements.txt` into the
   application repository root, or use this repository as the application monorepo's governance layer.
2. **Replace sample data**: reset `uat-registry.json` to your real UAT decisions (real commit SHAs), list the
   real UAT approvers in `uat-approvers.json`, write the manifest for your next release and pin the registry
   (`uat_registry_sha256`, see runbook RB-12).
3. **CODEOWNERS**: replace `your-org/...` with real team slugs.
4. **Pin actions** to commit SHAs (see docs/security-review.md §3).
5. **Deployment integration**: provide an executable `deploy/deploy.sh <sha>` (called by `production-gate.yml`).
6. **Create the `production` environment** with required reviewers, prevent self-review, deployment branch `main`.
7. **Apply branch protection / rulesets** per [docs/branch-protection.md](docs/branch-protection.md)
   (export existing rules first for rollback).
8. **Dry run** on a sandbox repository: execute the four scenarios below before enabling on the real repo.
9. **Developer safety hooks** (recommended, never required for release safety): developers run
   `git config core.hooksPath .githooks`, then `python scripts/check_hooks.py --self-test` (see
   [Developer safety hooks](#developer-safety-hooks)).

## Developer safety hooks

Hooks give developers early warnings. They are **developer safety controls, not production governance
controls**: every authoritative check runs in GitHub Actions, no workflow reads hook output (guarded by
`test_no_workflow_depends_on_hooks`), and a release is blocked whether or not hooks ran.

```bash
git config core.hooksPath .githooks              # install (once per clone)
python scripts/check_hooks.py                    # health + registration check, exit 1 when unhealthy
python scripts/check_hooks.py --self-test        # also proves the installed hooks block a contaminated push
```

| Detects | Code |
|---|---|
| Hooks not installed / disabled (`core.hooksPath` unset, empty, `/dev/null`, `*.disabled`) | `HOOKS_NOT_INSTALLED`, `HOOKS_DISABLED`, `HOOK_DISABLED` |
| Incorrect path (missing directory, another directory, set globally) / broken symlinks | `INCORRECT_HOOKS_PATH`, `BROKEN_SYMLINK` |
| Missing, non-executable (git ignores it), corrupted (empty, CRLF, syntax) hook | `HOOK_MISSING`, `HOOK_NOT_EXECUTABLE`, `HOOK_CORRUPTED` |
| Checksum mismatch / outdated version vs. `.githooks/hooks.lock.json` on `origin/main` | `HOOK_MODIFIED`, `HOOK_OUTDATED` |
| Installed hooks that no longer block (behavioural self-test) | `SELF_TEST_FAILED` |

Every hook execution appends one record to `.git/release-governance/hook-audit.jsonl`:

```json
{"timestamp":"2026-12-07T07:09:35Z","hook":"post-merge","result":"WARNING","user":"Demo Dev",
 "git_branch":"feature/x","hook_version":"4","mode":"fallback","exit_code":0,"details":"Merge branch 'test' into feature/x"}
```

`result` is `PASSED`, `BLOCKED`, `WARNING`, `SKIPPED` or `ERROR`. The record is written in pure shell (no
Python needed); a failure to write it never changes the hook's outcome. The log is local and editable by the
developer, so it is developer feedback, never release evidence. Maintainers who change a hook bump its
`release-governance-hook-version` header and run `python scripts/check_hooks.py --write-lock`; CI fails when
the lock and the hooks differ.

## 2. Run locally

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python scripts/validate_manifest.py
python scripts/validate_uat_registry.py
python scripts/validate_release.py                                   # data-level checks
python scripts/validate_release.py --verify-git \
    --base-ref origin/main --release-ref origin/RP01122026 \
    --audit-file audit/out/local.jsonl --output audit/out/release-validation.json
python scripts/detect_test_merge.py --base origin/main --head origin/feature/payment --head-branch feature/payment
python scripts/build_traceability.py --production-ref origin/main --pre-deployment --offline
python scripts/create_audit_report.py --input audit/out --output audit/out/audit-report.json
python scripts/check_feature_records.py --repo ../enterprise-app --registry release-data/uat-registry.json
python -m pytest -q
python demo/run_acceptance.py --out acceptance-evidence     # acceptance criteria A1-A9 with recorded results
```

> The sample `release-data/` uses illustrative SHAs. `--verify-git` against them fails with `MISSING_COMMIT`
> until you record real SHAs from your repository. Data-level validation and the test suite pass as shipped.

## 3. Deploy to GitHub Enterprise

```bash
git init -b main
git add .
git commit -m "Add enterprise release governance"
git remote add origin https://github.example.com/example-org/enterprise-app.git
git push -u origin main
git push origin main:test main:stage            # create integration branches from main
```

Then: open a throw-away PR so every check reports once, add the reported check names to rulesets
(docs/branch-protection.md), configure the `production` environment, and enable Dependabot.

## 4. Test every scenario

Automated (real git repositories are built in temporary directories):

```bash
python -m pytest -q tests/test_release_validator.py -k scenario_a      # Scenario A
python -m pytest -q tests/test_release_validator.py -k scenario_b      # Scenario B
python -m pytest -q tests/test_release_validator.py -k scenario_c      # Scenario C
python -m pytest -q tests/test_release_validator.py -k scenario_d      # Scenario D
python -m pytest -q tests/test_uat_validation.py tests/test_manifest_validation.py
```

| Scenario | What the test does | Expected result |
|---|---|---|
| **A** PAYMENT passed, REPORTING failed, `test -> feature/payment` | Builds the topology, runs detection, validates a correct and a contaminated release | Detection: `TEST_MERGE_DETECTED`, `TEST_ARTIFACTS_PRESENT`, `TEST_ONLY_COMMITS`. Contaminated release: `BLOCKED` with `REJECTED_CONTENT_INCLUDED` (R1, R2), `TEST_ARTIFACTS_INCLUDED`, `UNATTRIBUTED_COMMITS`; correct release: `APPROVED`, proof holds. Audit: `RELEASE_BLOCKED` |
| **B** Developer repo vs. Release Manager fresh clone | `git clone --no-local` with no hook metadata; validates via `origin/*` refs | Same verdicts as A; base resolves to `refs/remotes/origin/main`; shallow clones are refused |
| **C** Cleanup conflict | Reverts the bad merge, UAT re-approves the reverted tip | `BLOCKED`: `CONTAMINATED_APPROVAL`, `TEST_MERGE_IN_APPROVED`; audit records `RELEASE_BLOCKED`; recovery (rebuild from P2 + cherry-pick P3, re-UAT) → `APPROVED`; audit chain verifies |
| **D** Hooks removed | `core.hooksPath` points to an empty directory; runs the CLI exactly as CI does | `validate_release.py` exits 1 (`BLOCKED`); `detect_test_merge.py` exits 1 |

Manual end-to-end on a sandbox GitHub repo: see the walkthroughs in
[docs/operations-runbook.md](docs/operations-runbook.md#scenario-walkthroughs-command-level).

## 5. Expected outputs

Blocked release (Scenario A, contaminated):
```
[ERROR] GIT/REJECTED_CONTENT_INCLUDED: 2 commit(s) of rejected feature REPORTING are in the release
[ERROR] GIT/TEST_ARTIFACTS_INCLUDED: 4 foreign test-branch commit(s) are in the release
[ERROR] GIT/UNATTRIBUTED_COMMITS: 3 commit(s) do not belong to any approved feature ...
Release RP01122026: BLOCKED (3 error(s), ...)          exit code 1
```
Approved release:
```
Release RP01122026: APPROVED (0 error(s), ...)          exit code 0
```
Detection:
```
[ERROR] TEST_MERGE_DETECTED: 'test' was merged into feature/payment (merge a6c31d36d70b, parent ... is on refs/heads/test)
[ERROR] TEST_ARTIFACTS_PRESENT: 3 merge commit(s) that exist only on 'test' are in the branch ...
[ERROR] TEST_ONLY_COMMITS: 1 commit(s) made directly on 'test' (temporary test code) are in the branch
{"blocking": true, "findings": 3}                          exit code 1
```
Real reports, never hand-written samples: run `python demo/setup_demo.py` and the validation commands below with
`--output` / `--report-dir`, or download a CI run's audit artifact (`gh run download <run-id>`). Formats:
[docs/audit-framework.md](docs/audit-framework.md), [docs/traceability-model.md](docs/traceability-model.md).

## 6. Validation commands (quick reference)

| Purpose | Command | Pass |
|---|---|---|
| Manifest | `python scripts/validate_manifest.py` | exit 0 |
| Registry (+ append-only, SoD, approvers) | `python scripts/validate_uat_registry.py --baseline base.json --submitter <login> --approvers release-data/uat-approvers.json` | exit 0 |
| Production-strength release data | `python scripts/validate_release.py --require-registry-pin --approvers release-data/uat-approvers.json` | exit 0 |
| Feature records (two repositories) | `python scripts/check_feature_records.py --repo <app clone> --registry <registry>` | exit 0, every selected feature `READY` |
| Release data | `python scripts/validate_release.py` | exit 0 |
| Release content proof | `python scripts/validate_release.py --verify-git --base-ref origin/main --release-ref <ref>` | exit 0, `proof.holds: true` |
| Branch flow | `python scripts/detect_test_merge.py --check-branches --base-branch <b> --head-branch <h>` | exit 0 |
| Test-merge scan | `python scripts/detect_test_merge.py --base <sha> --head <sha> --head-branch <b>` | exit 0 |
| Traceability | `python scripts/build_traceability.py --production-ref <sha> --deployment-id <id>` | exit 0 |
| Audit integrity | `python scripts/create_audit_report.py --input audit/out --require-events` | exit 0, `integrity_ok: true` |
| Unit tests | `python -m pytest -q` | all pass |

## 7. Production rollout checklist

- [ ] Toolkit copied into the application repository; `python -m pytest -q` passes in CI
- [ ] Real UAT registry seeded (real SHAs, approver IDs from the directory, evidence URIs)
- [ ] `uat-approvers.json` populated by Security Engineering; registry pinned in the production manifest
- [ ] `python demo/run_acceptance.py` passes; GHES sandbox verification (M1) recorded
- [ ] Manifest for the first governed release created and `--verify-git` passes locally
- [ ] CODEOWNERS team slugs replaced; teams exist with correct members
- [ ] Actions pinned to commit SHAs; Dependabot enabled for `github-actions` and `pip`
- [ ] GHES version confirmed for rulesets (`allowed_merge_methods`) and artifact actions v4
- [ ] Existing branch protection exported (rollback)
- [ ] Rulesets applied: `main` (2 approvals), `stage` (1), `test` (checks), `RS[0-9]*`/`RP[0-9]*` (push and creation restricted), `feature/**` (no force push)
- [ ] Merge commits only on `test`, `RS[0-9]*`, `RP[0-9]*`, `stage`, `main`; linear history **off**
- [ ] Required status check names verified on a test PR
- [ ] `production` environment: required reviewers, prevent self-review, `main` only
- [ ] `deploy/deploy.sh` integrated and tested in a non-production environment
- [ ] Scenario A–D dry run executed on a sandbox repository with GitHub UI merges
- [ ] Audit artifact retention and SIEM/archive forwarding agreed with the records owner
- [ ] Developers briefed; optional hooks announced (`git config core.hooksPath .githooks`)
- [ ] Release managers and UAT leads trained on docs/release-process.md and the runbook
- [ ] Security Engineering sign-off on docs/security-review.md, through the formal approval process

## Documentation
[Architecture](docs/architecture.md) · [Workflows](docs/workflow.md) · [Branch protection](docs/branch-protection.md) ·
[Release process](docs/release-process.md) · [Operations runbook](docs/operations-runbook.md) ·
**[Governance enhancements (review response)](docs/governance-enhancements.md)** ·
[Security review](docs/security-review.md) · [Failure analysis](docs/failure-analysis.md)
