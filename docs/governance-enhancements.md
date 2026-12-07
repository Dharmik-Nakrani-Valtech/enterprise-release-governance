# Governance Enhancements - Updated Design Proposal

Status: **proposal for technical review**. It extends the existing solution; nothing is rewritten.
Every claim marked *tested* is backed by an automated test that builds real git repositories. Run
`python demo/run_acceptance.py` to regenerate the evidence. Items marked *estimate* or *to confirm*
have not been measured or agreed yet.

## 1. Problem statement

Client process: `main → feature/*` (development), `feature/* → test` (QA, shared by all teams),
`main + selected features → RS-YYYY-MM-DD → stage` (Stage release; **UAT runs on Stage**),
`main + UAT-approved features → RP-YYYY-MM-DD → main` (Production release).
The gap is that **nothing binds "passed UAT on Stage" to the exact code that reaches Production**. In
practice it fails like this (reproduced by `demo/setup_demo.py`, Scenario A):

| Step | What happens | Consequence without controls |
|---|---|---|
| 1 | PAYMENT, CUSTOMER, REPORTING, INVENTORY are merged into `test`; three of them go to Stage via `RS-2026-11-19`, INVENTORY via `RS-2026-11-23` | normal |
| 2 | UAT on Stage: PAYMENT and CUSTOMER pass, REPORTING fails, INVENTORY is still pending | normal |
| 3 | A developer runs `git merge test` on `feature/payment` (to "get the latest") | `feature/payment` now contains REPORTING, INVENTORY and temporary debug code |
| 4 | The release is assembled from the `feature/payment` branch head | **failed and untested code ships under PAYMENT's approval** |

Local git hooks alone cannot close this. They are optional and bypassable with `--no-verify`, missing on fresh
clones, and never run for merges made in the GitHub UI.

## 2. Review concerns and the response

| # | Concern raised in the technical review | Response | Evidence |
|---|---|---|---|
| 1 | Show the gap with an actual example | §1 and Scenario A, reproduced end to end | A2, A3, A4 |
| 2 | Working end-to-end flow: feature → Test → Stage → UAT selection → Production → deployment checks | §6 demonstration script; pre-deploy re-verification added | A1-A4, M1 |
| 3 | Approved, failed and pending features from multiple teams; exactly what enters Production | Pending-UAT and "approved but not selected" features now appear in the decision table and are forbidden content | A1, A2 |
| 4 | Two repositories: how developer records reach the release owner, including missing or incomplete records | New `check_feature_records.py` reconciliation | A6 |
| 5 | Failure tests: missing hooks, conflicts, interrupted runs, repeated execution, safe recovery | New repeat/interrupt tests plus the existing Scenario C/D tests | A4, A7 |
| 6 | Owner, setup, rollback, effort, limitations, safeguards | §9-§12 | M2 |
| 7 | Decide on demonstrated results, not assumptions | Acceptance criteria agreed up front (§7), results recorded by a script | `run_acceptance.py` |
| 8 | Consider a less complex alternative | §11 comparison and phased rollout | - |
| 9 | Do not predetermine "for or against git hooks" | Hooks are advisory only; every control is server-side; hooks can be dropped without losing any guarantee | A4 (Scenario D) |

## 3. Updated architecture

```
 Application repository (developers)                    Release owner records (same or separate repo)
 ───────────────────────────────────                    ──────────────────────────────────────────────
 feature/* ──PR──> test (QA env, shared)                uat-registry.json   (append-only decisions, SHA-bound)
     │                                                  uat-approvers.json  (who may decide, per feature)
     │                                                  release-manifest.yaml (selection, target, registry pin)
     ▼
 RS-* = main + merge --no-ff <selected SHA> ──PR──> stage (UAT env)
     │      Release Validation, target stage: PENDING allowed, FAILED / unrecorded blocked
     │
     │   check_feature_records.py: what was deployed to Stage vs. what was recorded
     │   (MISSING / INCOMPLETE / ORPHAN / REWRITTEN / CONTAMINATED / UNTESTED → READY / RELEASED / NOT_READY)
     ▼
 RP-* = main + merge --no-ff <UAT-approved SHA> per feature + governance-only commit
     │
     ├─ Release Validation (required on stage, main)   trusted tooling + approver list from the PR base
     └─ PR into main  → Production Gate / gate (required), one queue per PR
                          ├─ branch source = RP-*, target production, created_by = PR author
                          ├─ registry append-only + approver allow-list vs. previous main
                          ├─ manifest ↔ registry cross-check, registry pin REQUIRED
                          ├─ commit-set proof: Release = Approved − Excluded − Shared-branch artifacts
                          │  (shared = test, stage, RS-*; strict merges; exact governance files)
                          ├─ every approved SHA was deployed to Stage (UNTESTED_APPROVAL)
                          └─ traceability (pre-deployment)
                        merge → Production Gate (push) → deploy job (environment reviewers)
                          ├─ checked-out SHA == gated SHA, on main
                          ├─ RE-VERIFY against the CURRENT registry (expired / revoked meanwhile?)
                          ├─ deploy/deploy.sh <sha>
                          └─ traceability with deployment record + hash-chained audit (400 days)
```

Control authority is unchanged: everything that can block is server-side. `.githooks/` gives early warnings only.

## 4. Design changes

| Change | Why | Where |
|---|---|---|
| **Pending UAT is excluded content.** A feature whose latest decision is PENDING (and that the manifest does not approve) is listed as `EXCLUDED / UAT_PENDING`, and its commits are forbidden | Before, pending code was caught only as "unattributed". Now the report names the feature and the reason | `validate_release.py` |
| **Decision table covers every registry feature**: `APPROVED`, `BLOCKED`, or `EXCLUDED` with `MANIFEST_REJECTED`, `REGISTRY_FAILED`, `UAT_PENDING` or `NOT_SELECTED` | The release owner sees exactly what enters Production and why | `validate_release.py` |
| **Approver allow-list** (`release-data/uat-approvers.json`, owned by Security Engineering): new PASSED/FAILED/REVOKED decisions must name an active approver authorised for that feature; released approvals must name a listed, authorised approver | Approver identity was free text; a UAT-lead PR could name anyone | `validate_uat_registry.py --approvers`, `validate_release.py --approvers` |
| **Back-dated decisions are errors** (per feature) | The latest timestamp wins, so a back-dated REVOKED was silently ignored. Checking per feature avoids false blocks from parallel release branches | `validate_uat_registry.py` |
| **Registry pin required for production** (`--require-registry-pin`) | The pin was optional and unset, so the release was not bound to the registry revision it was approved against | `validate_release.py`, `production-gate.yml` |
| **Pre-deployment re-verification** against the current registry on `main` | The environment approval can wait days; approvals can expire or be revoked in between | `production-gate.yml` deploy job |
| **Checked-out SHA = gated SHA** assertion before deploy | Deploy exactly what was approved | `production-gate.yml` |
| **Trusted tooling**: the gate and release validation run validators, schemas and dependencies from the PR base, never from the PR | A PR could weaken the validator that judges it | `production-gate.yml`, `release-validation.yml` |
| **Registry append-only + approvers checked in the Production Gate** on every event, including pushes | Previously only PR Validation did it, so admin merges or direct pushes escaped | `production-gate.yml` |
| **Two-repository reconciliation** | Developer and release-owner records drift. Gaps must be visible before a release is assembled | `scripts/check_feature_records.py` |
| `NEWER_FAILURE` compares parsed times | String comparison was wrong across UTC offsets | `validate_release.py` |
| Release id is read with the strict (duplicate-key-rejecting) loader | Consistency with the validators | `production-gate.yml` |
| An all-zero `before` SHA on push is handled | The recreated-branch edge case | `production-gate.yml` |
| CODEOWNERS fixed (`/hooks/` → `/.githooks/`) and extended (`/tests/`, `/requirements.txt`, `/deploy/`, approvers) | The hook scripts were unowned; weakening a test weakens a control | `.github/CODEOWNERS` |
| Documentation pointed to a non-existent `hooks/` directory | Developers following the docs silently got no hooks | README, runbook, hooks |
| Deployment contract (`deploy/README.md`, `deploy.sh.example`) | The integration point was undocumented | `deploy/` |
| Configuration guards: CODEOWNERS paths exist, hook path in docs is real, sample data passes strict options | Catch this class of defect in CI | `tests/test_governance_hardening.py` |

## 5. Control framework (additions to [architecture.md §4](architecture.md#4-control-framework))

| ID | Control | Type | Implementation | Tested |
|---|---|---|---|---|
| C-13 | Pending/unselected features are excluded content | Preventive | `cross_validate` | A2 |
| C-14 | Approver allow-list per feature | Preventive | `--approvers` | A8 |
| C-15 | Back-dated decision rejection (per feature) | Preventive | append-only check | A8 |
| C-16 | Mandatory registry pin for production | Preventive | `--require-registry-pin` | A8 |
| C-17 | Pre-deployment re-verification + SHA identity | Preventive | deploy job | A2 (logic). Workflow wiring is M1 |
| C-18 | Trusted tooling for gating workflows | Preventive | base-commit checkout | M1 |
| C-19 | Two-repository record reconciliation | Detective | `check_feature_records.py` | A6 |
| C-20 | Repository configuration guards (incl. hooks executable) | Detective | unit tests | A9 |
| C-21 | RS/RP naming and target binding (`release_id` = branch, RS → stage, RP → production) | Preventive | schema, `--expected-target` | A10 |
| C-22 | Stage binding: a production approval must name a commit deployed to Stage | Preventive | `UNTESTED_APPROVAL` | A10 |
| C-23 | `stage` and `RS-*` treated as shared branches (detection, proof, hooks) | Preventive | `integration_branch_patterns` | A10, A11 |
| C-24 | Release creator identity = PR author; creator/approver segregation | Preventive | `--release-actor` | A10 |
| C-25 | Strict assembly merges by default (no hand-edited merge results) | Preventive | `strict_merges: true` | A11 |
| C-26 | Shared-branch merge/squash detected by message inside approved commits (survives a reset of `test`) | Preventive | `TEST_MERGE_IN_APPROVED`, `TEST_SQUASH_DETECTED` | A11 (G1 for edited messages) |
| C-27 | Hook health check: exists, executable, checksum, not corrupted, version current (developer safety) | Detective | `check_hooks.py`, `.githooks/hooks.lock.json` | A12 |
| C-28 | Hook registration verification: missing, disabled, incorrect path, broken symlinks, stale copies | Detective | `check_hooks.py` | A12 |
| C-29 | Hook behavioural self-test: installed hooks block a contaminated push | Detective | `check_hooks.py --self-test` | A12 |
| C-30 | Hook audit record per execution (`timestamp, hook, result, user, git_branch`), local, never evidence | Detective | `.githooks/_hook_audit.sh` | A12 |
| C-31 | Authority guard: no workflow uses hooks or hook-written data | Preventive | `test_no_workflow_depends_on_hooks` | A12 |
| C-32 | Approval metadata in the manifest (`uat_entry_id`, `approved_by`, `approved_at`) equals the registry's latest decision; mandatory in the gate | Preventive | `APPROVAL_MISMATCH`, `--require-approval-metadata` | A13 |
| C-33 | Hotfix and bugfix branches are recordable feature branches (schemas) | Preventive | manifest and registry schemas | A13 |
| C-34 | Reverse-merge incident record: when (`merged_at`, `detected_at`), who (`merged_by`, `committed_by`, `detected_by`), branch, commit; `REVERSE_MERGE_DETECTED` audit event | Detective | `scripts/reverse_merge.py` in PR validation, hooks and release validation | A14 |
| C-35 | Cleanup status per incident (`NOT_STARTED`, `REVERTED`, `REVERTED_WITH_CONFLICT`); release blocked until the merge is gone | Preventive | `reverse_merges` in the release report | A14 |
| C-36 | Recovery reference on every block (error code → runbook entry), in the report, step summary and audit | Corrective | `RECOVERY_RUNBOOK`, `recovery_for` | A14 |
| C-37 | Release proof certificate: every release commit with its class (APPROVED + feature, ASSEMBLY_MERGE, GOVERNANCE, or violation REJECTED / TEST_ARTIFACT / UNATTRIBUTED), release and certificate digests | Detective | `build_certificate` in `scripts/verify_release_contents.py` | A15 |
| C-38 | Independent re-check of the certificate from git alone (coverage, claims, recomputed exclusion, freshness); `RELEASE_CERTIFICATE_VERIFICATION` audit event; gate step | Preventive | `scripts/verify_release_certificate.py`, production gate | A15 |
| C-39 | Commit-level traceability: every production commit → release → feature → PR → UAT approval → approver; `UNTRACEABLE_COMMITS` blocks; approver checked against the allow-list; manifest approval must name the registry entry | Preventive | `scripts/build_traceability.py` (gate, pre-deployment; deploy, post-deployment) | A16 |
| C-40 | Traceability reports: `traceability.json`, `traceability.md`, `traceability-commits.csv` in the audit artifact; single-commit lookup (`--commit`); `TRACEABILITY_COMMITS` audit event | Detective | `--report-dir`, `--commit` | A16 |
| C-41 | Central ref policy: with an `origin` remote, short branch names and patterns resolve to `origin/*` only; local-only branches never count | Preventive | `GitRepo.resolve`, `expand_branches` | A17 |
| C-42 | Clone consistency check: stale / pruned / unfetched refs, local-only governance data and audit events, shallow clone, `central_state_digest` | Detective | `scripts/check_clone_state.py` | A17 |
| C-43 | Central manual governance records (Governance Record workflow); local `--append` refused outside CI | Preventive | `governance-record.yml`, `create_audit_report.py` | A17 |
| C-44 | Rule 10: copies (rebase / cherry-pick) of other teams' commits that reached a shared branch, identified by patch-id and the owner named in the merge into test | Preventive | `shared_branch_contributions`, `FOREIGN_CHANGE_COPIED` | A18 |
| C-45 | Hook lock verified in PR Validation (`check_hooks.py --verify-lock`) | Detective | `pr-validation.yml` | A12 |
| C-46 | Tamper-resistant git wrapper: `--no-replace-objects`, grafts disabled, `core.fsmonitor=false`, redirecting `GIT_*` env scrubbed | Preventive | `GitRepo._run` | A19 |
| C-47 | Tampering indicators in the clone check: `LOCAL_HISTORY_OVERRIDE`, `ORIGIN_UNEXPECTED` (credentials masked), `ALTERNATE_OBJECTS` | Detective | `check_clone_state.py` | A19 |
| C-48 | Safe recovery commands only (exact `<merge-sha>^1`, stash before restore, rename instead of delete, no force push); enforced by a repository scan | Preventive | hooks, detector, runbook, `test_no_unsafe_command_is_recommended` | A19 |

## 6. Demonstration script (actual branching and release process)

Prerequisite: `python demo/setup_demo.py --path ../governance-demo`. It builds `app/` (developers),
`governance/` (release owner, a separate repository), `origin.git/` (stand-in for GHES) and `data/`. All
commands below run in `../governance-demo/app`; `V` stands for
`python scripts/validate_release.py --verify-git --repo . --base-ref main --approvers ../data/uat-approvers.json`.
Results were recorded on 2026-12-07 from this working tree. Re-run to refresh them.

| # | Step | Command (abbreviated) | Expected and recorded result |
|---|---|---|---|
| 1 | QA: four teams share Test | `git log --oneline --graph test` | PAYMENT, CUSTOMER, REPORTING, INVENTORY merged into `test`, plus a temporary debug commit |
| 2 | Stage release 1 (selected for UAT, PENDING) | `V --manifest ../data/manifest-stage.yaml --registry ../data/uat-registry-stage.json --release-ref RS-2026-11-19 --expected-target stage` | exit 0, `APPROVED`; PAYMENT, CUSTOMER, REPORTING `SELECTED_FOR_UAT` |
| 3 | Stage release 2 (team B) | `V --manifest ../data/manifest-stage-2.yaml --registry ../data/uat-registry.json --release-ref RS-2026-11-23 --expected-target stage` | exit 0, `APPROVED` |
| 4 | UAT decisions on Stage are appended, never edited | `python scripts/validate_uat_registry.py --registry ../data/uat-registry.json --baseline ../data/uat-registry-stage.json --approvers ../data/uat-approvers.json`; then `--registry ../data/uat-registry-history-edited.json --baseline ../data/uat-registry.json` | exit 0 (7 entries); second: exit 1, `HISTORY: entry UAT-0006 was modified` |
| 5 | The accident: `test` → `feature/payment` | `python scripts/detect_test_merge.py --base main --head feature/payment --head-branch feature/payment` | exit 1: `TEST_MERGE_DETECTED`, `TEST_ARTIFACTS_PRESENT`, `TEST_ONLY_COMMITS` |
| 6 | The hook warns early | `python scripts/check_hooks.py` → `HOOKS_NOT_INSTALLED`; `git config core.hooksPath .githooks`; `python scripts/check_hooks.py --self-test` → `HEALTHY`; then `git switch feature/payment && git push origin feature/payment` | `PUSH BLOCKED`, one `BLOCKED` line in `.git/release-governance/hook-audit.jsonl` (developer safety only; `--no-verify` skips it, CI still blocks) |
| 7 | The PR policy blocks it in GitHub | `--check-branches --base-branch feature/payment --head-branch test` | exit 1: `FORBIDDEN_BRANCH_FLOW` |
| 8 | Records reach the release owner (two repositories) | `python scripts/check_feature_records.py --repo . --registry ../governance/release-data/uat-registry.json --base-ref main` | exit 0: PAYMENT and CUSTOMER `READY`, REPORTING `NOT_READY (UAT_FAILED)`, INVENTORY `NOT_READY (UAT_PENDING)` |
| 9 | Same, with incomplete developer records | `--registry ../data/uat-registry-incomplete.json` | exit 1: `MISSING_RECORD` (inventory, on Stage), `INCOMPLETE_RECORD` (customer), `UNTESTED_APPROVAL` (search, never on Stage) |
| 10 | Production release (correct) | `V --manifest ../data/release-manifest.yaml --registry ../data/uat-registry.json --require-registry-pin --require-approval-metadata --release-ref RP-2026-12-01 --expected-target production` | exit 0, `APPROVED`, proof holds; INVENTORY `EXCLUDED (UAT_PENDING)`, REPORTING `EXCLUDED` |
| 11 | Release assembled from the contaminated head | same, `--release-ref RP-2026-12-01-BAD` | exit 1, `BLOCKED`: REPORTING and INVENTORY content, Test artifacts, unattributed commits |
| 12 | Pending feature slipped into the release | same, `--release-ref RP-2026-12-01-PENDING` | exit 1, `BLOCKED`: INVENTORY named |
| 13 | A Stage manifest used for Production | `V --manifest ../data/manifest-stage.yaml --registry ../data/uat-registry-stage.json --release-ref RS-2026-11-19 --expected-target production` | exit 1, `TARGET` |
| 14 | Cleanup by revert (Scenario C), then safe recovery | `V --manifest ../data/manifest-scenario-c.yaml --registry ../data/uat-registry-scenario-c.json --release-ref RP-2026-12-01-C`; runbook RB-04 | exit 1, `BLOCKED`: `CONTAMINATED_APPROVAL`, `TEST_MERGE_IN_APPROVED`, `UNTESTED_APPROVAL`. Rebuild from the approved SHA gives `APPROVED` (test A4) |
| 15 | Plain-language explanation | `python ../tools/explain_report.py <report.json>` | lists approved/excluded features and offending commits |
| 16 | Hooks removed (Scenario D) | `git config core.hooksPath /nonexistent`, then repeat step 11 | still `BLOCKED`: hooks are not the control |
| 17 | Interrupted and repeated runs | covered by A7 tests | identical verdicts and digests. A truncated audit blocks the next mandatory run (exit 3) |
| 18 | Production deployment checks | GHES sandbox only (M1) | gate on PR, environment approval, SHA identity, re-verification, traceability |

## 7. Acceptance criteria (agree before the demo)

Recorded by `python demo/run_acceptance.py --out acceptance-evidence`, which writes
`acceptance-results.md` and `.json` with the commit, environment and per-test outcome.

| ID | Criterion | How proven |
|---|---|---|
| A1 | UAT-approved code is preserved and every approved feature reaches the release | automated |
| A2 | No failed, pending, revoked, unselected or cherry-picked unapproved change reaches the release | automated |
| A3 | No Test-only commit reaches the release | automated |
| A4 | A Test-to-feature merge is blocked by CI even without hooks, and safe recovery restores a releasable state | automated |
| A5 | Shared Test keeps working: branches that never merged Test are not flagged, and a fresh clone gives the same verdict | automated |
| A6 | Missing, incomplete, orphaned, rewritten or contaminated records are reported and block selection | automated |
| A7 | Interrupted and repeated runs are safe, and audit failures fail closed | automated |
| A8 | Approvals cannot be forged, back-dated, rewritten or self-granted, and the release is pinned to its registry | automated |
| A9 | Repository configuration is consistent | automated |
| A10 | Client process enforced: RS Stage releases (PENDING allowed, FAILED/unrecorded blocked), RP only with commits tested on Stage, branch flows, targets and creator identity | automated |
| A11 | Bypasses found in the review stay closed, without false positives for squash-merges into `test` | automated |
| A12 | Hook reliability: missing, disabled, wrongly installed, broken, outdated hooks are detected; installed hooks proven by self-test; every hook run audited locally; no workflow depends on hooks | automated |
| A13 | Central governance layer with no hooks: manifest (incl. approval metadata), registry fields, engine checks (feature exists, passed UAT, rejected excluded, no unidentified change) | automated |
| A14 | Reverse merge governance: incident recorded (when, who, branch, commit), detected without hooks, incomplete or conflicted cleanup blocked and audited, recovery documented and proven | automated |
| A15 | Release integrity: Release = Approved − Rejected − Foreign test artifacts proven per commit; independent re-check rejects tampered, forged, incomplete and stale certificates | automated |
| A16 | Traceability: every production commit traces to release, feature, PR, UAT approval and authorised approver; untraceable commits block; JSON/Markdown/CSV reports | automated |
| A17 | Multi-repository: four clones reach the same verdict; local-only data ignored, refused or reported | automated |
| A18 | Failure modes: force push, rebase, missing manifest or registry fail closed | automated |
| A19 | Security: tampering cannot change the verdict and is reported; no unsafe command recommended | automated |
| G1 | Known gap: Test content under a new identity (edited squash message; custom-message merge then reset of `test`) | recorded as **OPEN** (expected failure) until §14 is built |
| M1 | Enforcement on the real GHES instance (required checks, rulesets, CODEOWNERS, environment) blocks a UI merge and a deployment | manual, sandbox repository |
| M2 | Owner, effort, setup and rollback accepted | sign-off |

Result on 2026-12-07 for this branch (uncommitted working tree, Python 3.9 locally; the CI interpreter 3.12
has not run the suite yet - part of M1): **A1-A11 PASS, 115/117 tests passed, 2 expected failures (G1 OPEN).
M1 and M2 open.** The earlier "A1-A9 PASS, 78/78" result was recorded before the review in §13 and did not
cover the bypasses found there.

## 8. GHES sandbox verification (M1) - to execute before rollout

1. Create a sandbox repository and push `../governance-demo/app` with all branches.
2. Apply the rulesets from [branch-protection.md](branch-protection.md), create the `production` environment
   with reviewers, and set CODEOWNERS teams.
3. Open PRs: `test → feature/payment` (expect red `branch-policy`), `RS-2026-11-19 → stage` (expect green
   `validate-release`), `RP-2026-12-01-BAD → main` (expect red `gate`), `RP-2026-12-01 → main` (expect green).
   Try the UI merge on a red PR. The workflows have only been parsed locally, never executed on GitHub; this
   step is their first real run.
4. Merge the green PR and approve the environment. Expect the deploy job to stop at `deploy/deploy.sh not found`
   until the deployment integration exists. Record links and screenshots in the evidence folder.

## 9. Support model, setup and rollback

| Topic | Proposal |
|---|---|
| Support owner | **To be named by the client delivery lead.** Suggested shape: Platform Engineering owns workflows and runners, Release Management owns the manifest and process, Security Engineering owns the approver allow-list, schemas and scripts (CODEOWNERS already reflects this) |
| Setup | README §1 plus the rollout checklist. New steps: seed `uat-approvers.json`, pin the registry in each production manifest, configure `deploy/deploy.sh`, mark `Production Gate / gate` and `Release Validation / validate-release` as required |
| Bootstrap (one time) | Gating workflows run tooling from the PR **base**, so the PR that introduces this version runs against the previous scripts. Those reject the new flags (`--approvers`, `--require-registry-pin`). Merge this change **before** marking `Production Gate / gate` as required, or through a documented, audited one-time approval. Never by disabling protection |
| Rollback | Rulesets are exported before change (branch-protection.md). Removing the required checks restores the previous process without touching code or history: the tooling is read-only and rewrites nothing. Re-deploy a previous SHA with `workflow_dispatch` (`production_ref`), which is re-verified first |
| Operational effort | *Estimates, to be measured in the pilot:* initial setup 3-5 person-days (rulesets, environment, deploy integration, sandbox run). Per release, release manager 15-30 min (manifest, pin, assemble from SHAs). Per UAT decision, about 5 min (registry PR). Ongoing support about 1-2 h/month (dependency and action updates, approver list) |
| Training | Developers: "never merge `test` into a feature" plus the recovery procedure. UAT leads: registry entries. Release managers: release-process.md and the runbook |

## 10. Risk register

| Risk | Likelihood / impact | Mitigation | Status |
|---|---|---|---|
| Admin bypass of rulesets | low / high | empty bypass lists, `enforce_admins`, monthly audit-log review | accept with owner |
| Approver identity is still asserted in data: an allow-listed UAT lead could record another listed lead's id | low / high | CODEOWNERS (uat-leads) on the registry, SoD submitter check, approvers owned by Security. **Next step:** verify the GitHub reviewer of the registry PR equals the named approver (API check) | open - decide in review |
| Hand-retyped rejected change (no shared patch-id) | low / medium | unattributed rule outside approved SHAs, code review of release PR | accept |
| Separate governance repository: the gate in the app repo must read a pinned revision of the registry from another repository | medium / medium | reconciliation shows drift. Pin the governance repo commit in the manifest when split | open - design if two repos are chosen for enforcement (today: same repo) |
| Trusted-tooling rule means schema or validator changes need their own PR before use | certain / low | document it. Governance changes are released first | accept |
| GHES version gaps (rulesets, artifact v4, sparse checkout) | medium / medium | verify in the sandbox (M1) | open |
| Actions not SHA-pinned | medium / high | pin before go-live, Dependabot | open - rollout checklist |
| Deployment integration not built | certain / blocks deploys | fails closed. `deploy/README.md` contract | open |

## 11. Alternatives compared

| Option | What it is | Catches Scenario A | Binds UAT to the shipped SHA | Pending/failed proof, cherry-picks | Complexity |
|---|---|---|---|---|---|
| 0. Current process | manual selection | no | no | no | none |
| 1. **Server-side minimum** | rulesets (merge commits, no force push, PR only), CODEOWNERS, one required check: branch policy plus "no `test` ancestry in PR" (`detect_test_merge.py` only) | yes, for the merge itself | no | no | low: 1 workflow, no data files |
| 2. **This solution** | Option 1 plus UAT registry, manifest, commit-set proof, trusted gate, pre-deploy re-check, reconciliation, audit | yes | yes | yes | medium: 9 scripts, 3 data files, 6 workflows |
| 3. Feature flags / trunk-based | everything ships dark; failed features stay switched off | n/a (no feature branches) | at runtime, not in git | different model | high: application changes, flag governance |
| Hooks only | `.githooks/` | partly (bypassable, not UI merges) | no | no | low, but **not a control** |

**Recommendation:** roll out in phases so complexity is paid for only where it buys protection.
Phase 1 is Option 1, deliverable in days, and closes the accidental merge itself. Phase 2 adds the registry,
manifest and release proof, which closes "the wrong version shipped". Phase 3 adds the trusted gate,
pre-deploy re-check and reconciliation. Decide each phase on the recorded acceptance results. The hooks
remain optional in every phase.

## 12. Known limitations

The existing limitations in [architecture.md §10](architecture.md#10-known-limitations-stated-honestly) still
apply. Also:

- The reconciliation attributes Test deployments by first-parent ownership. A feature merged into Test from
  an unnamed temporary branch is reported as missing a record. That is safe, but noisy.
- The approver allow-list proves the named approver was entitled to decide, not that they personally made
  the entry (see the risk register).
- Pre-deploy re-verification runs at data level (approvals, expiry, revocation, approvers). Content
  proof is not repeated, because the commit is identical to the gated one.
- Local runs used Python 3.9. CI pins 3.12, which has not run the suite yet (first run in M1).
- Known gap G1 (§14): shared-branch content re-created under a new commit identity is not detected.
- Release records on shared branches conflict on `stage` when several RS branches carry them (§15).
- Rolling back to a previous Production SHA re-verifies its UAT approvals; an approval that has expired since
  blocks the rollback. Decide whether rollback re-verification ignores expiry (it must still honour REVOKED).
- The gate reads the approver allow-list from the PR base; a newly added approver can approve only after the
  allow-list change is merged.

## 13. Review of the previous version

The previous version was attacked in throw-away repositories before this change. Each attack is now a
regression test in `tests/test_client_process.py` (acceptance A11, or G1 when still open).

| # | Attack or defect | Before | Now |
|---|---|---|---|
| a | `git merge --squash test` into a feature before UAT approval (default message) | release `APPROVED`, failed code shipped | blocked: `TEST_SQUASH_DETECTED`, `TEST_MERGE_IN_APPROVED` |
| a' | Same with an edited message | `APPROVED` | **still `APPROVED` - G1, open** |
| b | Assembly merge with extra code added during the merge | `APPROVED` with a warning | blocked: `MANUAL_MERGE_RESOLUTION` (`strict_merges` default on) |
| c | Script added under `release-data/` in a "Release data" commit | `APPROVED` (whole folder trusted) | blocked: only the three exact data files count as governance commits |
| d | Test merged into a feature, then `test` reset from `main` | `APPROVED` | blocked by message (`Merge branch 'test'`) |
| d' | Same with a custom merge message | `APPROVED` | **still `APPROVED` - G1, open**; caught while `test` history is kept |
| e | `created_by` in the manifest names someone else | `APPROVED` | blocked: `IDENTITY` (`--release-actor` = PR author) |
| f | Audit file rewritten with a recomputed chain | verifies | unchanged - documented (T12); needs external anchoring |
| g | Reconciliation after a release reported released features as untested | false errors | `RELEASED` readiness |
| h | A newer PENDING version blocked the approved older version in the manifest | false block | manifest version is judged |
| i | Detector missed a squash of `test` | not detected | detected by message |
| j | Squash-merge of a feature into `test` made a correct release fail | false block | `SQUASH_DEPLOYMENT` warning |
| - | Hooks committed without the executable bit: git ignored them on every clone | hooks never ran | fixed, guarded by a test |
| - | Approver allow-list read from the PR under review | PR could add its own approver | read from the PR base |
| - | One global concurrency group for the gate: a deployment waiting for approval blocked every PR's gate | queueing | one queue per PR, one for `main` |
| - | Deploy job lacked `pull-requests: read` for final traceability | likely failure on GitHub | granted |
| - | No `.gitattributes`: CRLF checkouts change the registry bytes and break the pin | pin mismatch on Windows | LF enforced |
| - | Process mismatch: tooling assumed UAT on `test` and `release/*` branches | wrong model | RS/RP process, UAT on Stage, `stage`/`RS-*` shared |

## 14. Content-level check (design)

Goal: close G1 - content from a shared branch that enters an approved feature under a new commit identity.
Proposal, not built:

1. **Archive shared-branch tips before any reset.** A scheduled job (and the runbook step for resets) pushes
   `refs/archive/test/<date>` before `test` is reset. Archived refs are passed as extra integration refs, so
   the structural check still sees old Test merges (closes d' while the archive is kept). Cost: low.
2. **Hunk fingerprints of shared-only changes.** For each commit that exists only on `test`/`stage`/`RS-*`
   (T and forbidden sets), store normalised added-line hunks (whitespace-stripped, hashed per hunk of at least
   N lines). For each approved feature, compute the same over `merge-base(main, sha)..sha` and report any
   fingerprint match as `SHARED_CONTENT_IN_APPROVED` (closes a', most hand copies). Cost: medium; false
   positives possible for generated or boilerplate code, so start as a warning and tune N in the pilot.
3. **Optional: Test-only marker files.** Temporary Test code (`debug.cfg`, stubs) lives under a reserved
   path or carries a marker; any marker in a release blocks. Cheap and precise for the most dangerous class.

Acceptance: the two G1 tests pass (their `xfail` markers are then removed) and the full suite shows no new
false positives on the client's own history (dry run over the last N releases).

## 15. Release records on shared branches

Finding (reproduced while building the demo): the manifest and registry are committed on each release
branch. Two RS branches that both change `release-data/` conflict when the second is merged into `stage`,
and resolving the conflict on GitHub merges `stage` into the RS branch, which the policy forbids.

| Option | How | Effort | Trade-off |
|---|---|---|---|
| A. Records in the separate governance repository (recommended) | RS/RP branches carry code only. Workflows check out the governance repo at a commit pinned in the PR description or a status; the registry pin binds it | medium (workflow changes, cross-repo token with read-only scope) | matches the two-repository model the client asked about; one more repository to protect |
| B. One file per release | `release-data/releases/<release_id>.yaml`; the registry is updated only on `main` through its own PR flow (allow `uat/*` → `main` for registry-only changes) | medium | stays in one repository; needs a registry-only branch flow into `main` and a path rule in the gate |
| C. Process rule only | at most one open RS branch carries `release-data/`; others are validated with `--manifest <file>` | none | relies on discipline; the CI check for RS pushes without records fails |

Decision needed from the client before the pilot.
