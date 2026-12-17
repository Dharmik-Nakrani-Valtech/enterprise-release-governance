# Migration Plan

From the current state to the governed process described in [final-proposal.md](final-proposal.md). The current
state is the previous governance version on `main`, hooks where installed, and informal approvals. Each phase has
an exit criterion and its own rollback. No phase rewrites history, and every step can be undone by configuration.

## 0. Prerequisites

| Item | Owner | Notes |
|---|---|---|
| Support owner, environment reviewers, CODEOWNERS teams named | Client delivery lead | `release-managers`, `uat-leads`, `security-engineering`, `platform-engineering` |
| GHES version supports rulesets (or classic protection), environments, `actions/upload-artifact@v4`, sparse checkout | Platform engineering | Checked in Phase 0 (M1) |
| Runners with Python 3.12 and git ≥ 2.38, full fetch allowed | Platform engineering | |
| Deployment integration `deploy/deploy.sh` | Platform engineering | Contract in [deploy/README.md](../deploy/README.md). Until then, deploys fail closed |
| Actions pinned to SHAs; hashed requirements lock | Security engineering | Open item T13, before Phase 2 |
| Export of the current rulesets and branch protection | Platform engineering | Rollback baseline ([branch-protection.md](branch-protection.md#rollback)) |

## 1. Phases

| Phase | Scope | Steps | Exit criterion | Rollback |
|---|---|---|---|---|
| **0. Sandbox (M1)** | A copy of one repository on the client GHES | Run `demo/setup_demo.py` scenarios against GHES. Configure rulesets, the `production` and `governance-records` environments, required checks. Record PR links and screenshots | Every scenario blocks or passes as in `run_acceptance.py`; a UI merge and a deployment are blocked when they should be | Delete the sandbox |
| **1. Bootstrap** | Governance repository `main` | Merge `governance-hardening` **before** making `Production Gate / gate` required: the gates run tooling from the PR base, which the old scripts reject. Otherwise use one documented, audited approval. Never disable protection | New tooling on `main`; `check_hooks.py --verify-lock` passes in PR Validation | Revert the merge commit through a PR |
| **2. Data migration** | `release-data/` | Seed `uat-approvers.json` (Security). Add `approval` blocks (`uat_entry_id`, `approved_by`, `approved_at`) to open manifests. Set `release_id` to the release branch name. Pin `uat_registry_sha256`. Feature branches named `feature/`, `bugfix/` or `hotfix/` | `validate_manifest.py`, `validate_uat_registry.py` and `validate_release.py --require-registry-pin --require-approval-metadata` pass on the shipped data (A9) | Data PRs are additive. Revert them |
| **3. Report-only pilot** | One product team, 1–2 release cycles | Workflows run but are **not required**. Release managers read the reports and the block reasons. Developers install hooks (`git config core.hooksPath .githooks`, `check_hooks.py --self-test`) | Every block in the pilot is a real finding or a documented false positive with a fix; per-release effort measured (estimate 15–30 min) | Disable the workflows |
| **4. Enforce on Production** | `RP[0-9]*` and `main` | Mark `Production Gate / gate` and `Release Validation / validate-release` required. Rulesets: no force push or deletion, merge commits only. `production` environment reviewers | First RP release passes the gate and deploys with final traceability | Remove the required checks (ruleset export). The tooling is read-only |
| **5. Enforce on Stage and QA** | `RS[0-9]*`, `stage`, `test`, all teams | Required checks on `RS[0-9]*` and `stage`. PR Validation required on `feature/*` → `test` | Two Stage cycles without unplanned blocks | As Phase 4 |
| **6. Steady state** | All repositories | Audit Publish forwarded to SIEM/archive (RB-08); monthly review (admin bypasses, approver list, block trends); Governance Record workflow for all manual decisions | Operational model in place ([final-proposal.md §8](final-proposal.md#8-operational-model)) | n/a |

## 2. Changes people notice

| Who | Before | After |
|---|---|---|
| Developers | Merge from `test` to "get the latest" | Never. Rebase or merge from `main` only; the PR check blocks shared-branch content. Recovery messages give exact, safe commands |
| UAT leads | Approve a feature informally | One registry PR per decision for `(feature, version, commit SHA)`, with evidence; only allow-listed approvers |
| Release managers | Assemble from branch heads | Assemble RS/RP from **approved SHAs** with merge commits; manifest with approval metadata and registry pin; act on block codes using the runbook; record manual decisions with the Governance Record workflow |
| Security | — | Owns the approver allow-list, schemas and scripts (CODEOWNERS) |
| Auditors | Ask around | Audit artifact per run: certificate, traceability (JSON/Markdown/CSV), consolidated audit report |

## 3. Open-release cutover

Releases already in flight when Phase 4 starts:

1. Run `validate_release.py --verify-git` on the RP branch (report-only).
2. If it is blocked: rebuild the RP branch from approved SHAs (RB-03) or record the missing UAT decisions.
   Do not force push.
3. Releases that cannot be migrated in time ship under the old process with a documented exception, recorded
   as `EXCEPTION_APPROVED` with the Governance Record workflow.

## 4. Risks during migration

| Risk | Mitigation |
|---|---|
| Bootstrap deadlock (gate requires the new tooling, which is not on `main` yet) | Merge before marking the gate required (Phase 1) |
| False positives block a release | Report-only pilot (Phase 3); each block names its code and runbook entry |
| GHES feature gaps | Sandbox first (Phase 0) |
| Teams keep merging `test` into features | PR Validation blocks it; training; reverse-merge incidents show trends |
| G1 gap (edited squash message) | PR review and UAT on the exact SHA until the content-level check exists |
