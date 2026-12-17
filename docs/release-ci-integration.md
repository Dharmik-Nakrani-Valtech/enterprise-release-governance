# Release CI Integration and Confirmed Release Flow

This page aligns the governance toolkit with the confirmed release flow in the draft proposal
*CI for Release Branches* and with the history of the Databricks repository (`enterprise-data-hub-dbx-de`).
It also explains how the governance checks plug into the release-branch CI the proposal describes.

Evidence was read from the repository's remote branches on 2026-12-17. Commit IDs are shortened.

## 1. Confirmed flow

```
<feature> ──► test                                              QA (existing CI)
stage + selected features ──► RS<DDMMYYYY>[_suffix] ──► stage   Stage release, UAT on Stage
main + UAT-approved features ──► RP<DDMMYYYY>[_suffix] ──► main Production release
```

| Rule | What the toolkit now does |
|---|---|
| A feature is any branch that is not `main`, `test`, `stage` or a release branch | Teams keep their names (`feature_us_2401345`, `us_2408262_apex_ppap`, `add_salesforce_tables`). All of them are guarded: none may contain `test`, `stage` or an RS branch |
| RS is cut from `stage` | `stage` is the base of an RS release. Merging `stage` into an RS branch (as `RS10122026` did twice) is allowed and is not flagged as foreign content. The release proof for RS compares against `origin/stage` |
| RP is cut from `main` | The RP proof compares against `origin/main`. `stage`, `test` and RS branches are foreign to an RP release |
| Release names | `RS<DDMMYYYY>` or `RP<DDMMYYYY>`, optionally `_<suffix>` (`RS18112026_framework_changes`, `RP14122026_HOTFIX`). The date must be a real date. Workflow and ruleset patterns: `RS[0-9]*`, `RP[0-9]*` |
| Branch-name guard | A PR into `stage` must come from a valid RS branch, and a PR into `main` from a valid RP branch (`INVALID_RELEASE_NAME`, `FORBIDDEN_BRANCH_FLOW`) |

## 2. Answers to the proposal's open questions (from the repository history)

| # | Question (section 9) | Evidence | Answer |
|---|---|---|---|
| 1 | Which branch are RS and RP cut from? | `RS10122026` contains "Merge branch 'stage' into RS10122026" (`46bf88d7`, `3d92ab99`). `RP14122026` branches from `main` at `d34ee7be` and adds feature merges only | **Confirmed:** RS from `stage`, RP from `main` |
| 2 | Exact date format? | `RS16122026`, `RS10122026`, `RP14122026` (14 Dec 2026) | **`DDMMYYYY`**, not `YYYYMMDD` as the proposal's example `RS20261023` assumes. Use `RS[0-9]*` / `RP[0-9]*` |
| 3 | Is there a stage target in `databricks.yml`? | `databricks.yml` has `edh-test`, `edh-stage` and `edh-prod`. The existing CI already maps PRs into `stage` to `edh-stage` | **It exists.** The proposal's "dev and prod only" is outdated. Mapping: `test` → `edh-test`, `RS*`/`stage` → `edh-stage`, `RP*`/`main` → `edh-prod` |
| 4 | Refactor the test CI? | The test CI file is `.github/workflows/ci.yml`, not `ci-test-branch.yml`. It exists only on the `test` branch. It triggers on PRs into `stage` and `main`, but a PR uses the workflow files of its own merge result, and RS/RP branches cut from `stage`/`main` do not contain `ci.yml`. That is the likely reason no CI runs on release PRs today | Leave `ci.yml` alone (option b). Add `ci-release-branch.yml` to `stage` and `main` too, so release PRs can find it |
| 5 | Who approves stage and prod? | — | Still open: needs named owner groups |
| 6 | Do hotfixes bypass the branch-name guard? | `main` received direct hotfix PRs (`hotfix_prod_14122026` #829, `Hotfix_Kinaxis Prod Bug` #774) and other direct PRs (#822, #792, #793). `stage` received direct PRs (#821–#828) | **Decision needed.** With the guard, these PRs are blocked. Proposal: hotfixes go through `RP<DDMMYYYY>_HOTFIX` (and `RS<DDMMYYYY>_HOTFIX` for stage) |
| 7 | "Not staged before prod" check: warning or failure? | — | The governance release proof already **fails** an RP release whose commits did not pass UAT on Stage. That is stricter than the proposal's warning |
| 8 | Missing Databricks credentials fail release checks? | — | Yes (recommended). The governance checks need no Databricks credentials |

## 3. Findings that need a decision

| Finding | Evidence | Impact | Recommendation |
|---|---|---|---|
| **RS and RP are squash-merged** into `stage` and `main` | `RP14122026 (#825)` on `main` has one parent, its tree equals `origin/RP14122026`, and `RP14122026` is not an ancestor of `main`. No merge commits on `main`'s first-parent chain in the last 56 commits | Release Validation on the RP pull request works. But after a squash, the commit on `main` is a new commit: the Production Gate's post-merge check and traceability cannot link it to the approved feature commits, so deployments through the gate would be blocked | Allow only **merge commits** for RS → `stage` and RP → `main` in the rulesets (as [branch-protection.md](branch-protection.md) requires). Alternative: extend the gate to accept a squash whose tree equals the gated RP head (not built yet) |
| Direct PRs into `main` and `stage` | See question 6 | Blocked by the branch-name guard | Route through release branches; agree on the hotfix name |
| Release-looking names treated as features | `RP_HOTFIX_26112026`, `RP_26112026_code_standardizing`, `Rs18112026-framework-changes-bug-fix`, `RS_2413601`, `hotfix_prod_*` | They cannot be merged into `stage` or `main` | Use `RP<DDMMYYYY>_<suffix>` / `RS<DDMMYYYY>_<suffix>` |
| A feature merged `stage` into itself | "Merge branch 'stage' into feature_us_2311848_sap_address_details_tbl_clean" (`8e813514`) | Blocked by the PR check (foreign Stage content in a feature) | Update features from `main` only |
| A branch named `Main` next to `main` | `origin/Main` | Treated as a feature; easy to confuse with `main` | Delete or rename it after checking its content |
| Unpinned action in the deploy workflow | `deploy.yml` uses `databricks/setup-cli@main` | Supply-chain risk on the deploy path (outside this proposal's scope) | Pin to a SHA, as `ci.yml` already does |

All 13 current release branches (`RS…`, `RP…`) pass the new name check.

## 4. How the governance checks plug into the release CI

The toolkit ships [governance-checks.yml](../.github/workflows/governance-checks.yml), a reusable workflow
(`workflow_call`) with three jobs:

| Job | Runs on | Blocks |
|---|---|---|
| Branch guard | every PR | wrong branch flow; invalid release name; PR into `stage` not from RS, into `main` not from RP |
| Test merge detection | every PR and push | `test`, `stage` or RS content in a feature or RP branch; `test` or RS content in an RS branch |
| Release validation | PRs into `stage`/`main`, pushes to RS/RP | any commit that did not pass UAT (RP) or was not selected (RS); rejected features; test artifacts |

The proposal's `ci-release-branch.yml` calls it as one more job, next to its own checks:

```yaml
name: CI - Release Branches

on:
  pull_request:
    branches: [stage, main, "RS[0-9]*", "RP[0-9]*"]
    types: [opened, synchronize, reopened]
  push:
    branches: ["RS[0-9]*", "RP[0-9]*"]
  workflow_dispatch:

permissions:
  contents: read

concurrency:
  group: ci-release-${{ github.event.pull_request.number || github.ref }}
  cancel-in-progress: true

jobs:
  # ... the proposal's jobs: YAML lint, lint and notebook checks, unit tests, data contracts, bundle validate ...

  governance:
    uses: ./.github/workflows/governance-checks.yml
```

Required checks to add to the rulesets (names are `<caller job> / <job name>`):
- `governance / Branch guard`
- `governance / Test merge detection`
- `governance / Release validation`

Keep the job id `governance` stable: renaming it renames the checks and leaves the rulesets requiring checks
that never run (proposal section 7).

### Files to add to the Databricks repository

| Path | Purpose |
|---|---|
| `scripts/` (governance scripts), `schemas/`, `requirements.txt` (governance dependencies) | The checks themselves. Keep them separate from the Databricks code, for example under a `governance/` folder, and adjust `TOOLS` in `governance-checks.yml` |
| `release-data/` | Release manifest, UAT registry, approver allow-list |
| `.github/workflows/governance-checks.yml` | The reusable workflow above |
| `.github/workflows/production-gate.yml`, `uat-validation.yml`, `audit-publish.yml`, `governance-record.yml` | Deployment gate, registry checks, audit publishing and manual records. Add `CI - Release Branches` to the workflow list in `audit-publish.yml` |
| `.githooks/` | Optional developer early warning |

`pr-validation.yml` and `release-validation.yml` are not needed there: the release CI and `governance-checks.yml`
cover them.

These workflow files must exist on `test`, `stage` and `main`, because pull requests run the workflow files
of their own merge result.

## 5. What changed in the toolkit

| Area | Change |
|---|---|
| Branch model | One classifier for every tool: `governance_common.branch_kind` (main, test, stage, Stage release, Production release, otherwise feature) and `release_name_problem` (format and real date) |
| Branch policy | Feature = any other branch. `stage` may be merged into RS. PRs into `stage`/`main` need a valid RS/RP name |
| Detection | `stage` is not foreign to an RS branch. Feature discovery uses all non-shared, non-release branches instead of `feature/*` |
| Release proof | An RS manifest has `base_branch: stage` (checked: `BASE`), and its default integration branches are `test` only |
| Names and patterns | `R[SP]` + 8 digits + optional `_suffix`. Patterns `RS[0-9]*`/`RP[0-9]*` in workflows, hooks and manifests |
| Hooks | Guard every branch except `main`, `test`, `stage`. A new RS branch is compared with `stage`. Hook version 4 |
| CI | New reusable `governance-checks.yml`. Release Validation uses `origin/stage` as the base for RS |
| Tests | New tests for the confirmed flow: branch policy with real branch names, a free-form feature that merged `test`, an RS release cut from and updated from `stage` |
