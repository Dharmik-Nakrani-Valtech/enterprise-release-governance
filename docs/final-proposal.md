# Release Governance – Final Proposal

**Status:** proposal for decision. Implemented on branch `governance-hardening` and verified locally (247
automated tests, acceptance A1–A19). **Not yet run on the client GitHub Enterprise Server** (acceptance M1).
**Audience:** client delivery and technical leads, release management, security engineering, platform engineering.

---

## 1. Current Architecture

The client release process is:

```
main ──► feature/*            development
feature/* ──► test            QA, shared by all teams
main + selected features ──► RS-YYYY-MM-DD ──► stage     Stage release; UAT runs on Stage
main + UAT-approved features ──► RP-YYYY-MM-DD ──► main   Production release
```

The controls that exist today:

| Area | Today |
|---|---|
| Choosing what goes to Production | Release manager's judgement; approvals tracked outside git |
| Link between "passed UAT" and the code | None: an approval names a feature or branch, not a commit |
| Checking release content | Branch names and review; no commit-level check |
| Protection against `test → feature/*` | Local git hooks, where installed |
| Evidence | PR history and tickets; no single audit trail |

## 2. Problems

1. **The accidental reverse merge.** A developer runs `git merge test` on `feature/payment`. The branch now
   carries everything on `test`: failed-UAT features, other teams' unapproved work, temporary debug code and
   foreign commits. Releasing that branch ships all of it under PAYMENT's approval. This was reproduced end to
   end (`demo/setup_demo.py`, Scenario A).
2. **Approvals are not bound to code.** A branch can change after UAT, and nothing notices.
3. **Hooks cannot be the control.** Hooks are optional, can be skipped with `--no-verify`, are absent on fresh
   clones, and never run for merges made in the GitHub UI.
4. **Verdicts depend on the clone.** Local branches, stale refs and local files could change what a check sees.
5. **Copies hide their origin.** Squash, cherry-pick and rebase create new commits that no longer look like a
   `test` merge.
6. **No end-to-end traceability or audit trail** from a production commit back to its approver.

## 3. Risks

| Risk | Impact | Likelihood without controls |
|---|---|---|
| A failed-UAT feature reaches Production | Defective functionality, incident | Medium: one `git merge test` is enough |
| Another team's unapproved or unfinished work ships | Unreviewed code in Production | Medium |
| Temporary test code ships (debug flags, stubs) | Security and stability exposure | Medium |
| Approved code changes after UAT | Untested code in Production | Medium |
| Audit cannot show who approved what is running | Compliance finding | High |
| Unsafe recovery commands (`reset --hard`, force push) | Lost work and evidence, rewritten history | Medium under pressure |
| Tampered local clone gives a false "OK" | Wrong release decision by a release manager | Low, but undetectable today |

## 4. Updated Architecture

**Principle: hooks are developer safety controls. Production governance runs centrally, from a fresh clone,
as required checks.**

```mermaid
flowchart LR
  subgraph Data["Governance data (in git, CODEOWNERS)"]
    M[release-manifest.yaml<br/>release id, approved/rejected,<br/>approval metadata]
    R[uat-registry.json<br/>append-only, commit-bound]
    A[uat-approvers.json<br/>owned by Security]
  end
  subgraph CI["Central controls (GitHub Actions, required checks)"]
    PV[PR Validation<br/>branch flows, reverse merges]
    MV[Manifest / UAT Validation]
    RV[Release Validation<br/>commit-set proof + certificate]
    PG[Production Gate<br/>proof, certificate re-check,<br/>traceability, deploy]
    AP[Audit Publish]
  end
  subgraph Dev["Developer workstation (advisory)"]
    H[pre-push / post-merge hooks<br/>check_hooks.py]
    CS[check_clone_state.py]
  end
  Data --> CI
  CI --> E[(Audit evidence<br/>hash-chained, 400 days)]
  Dev -. early warning only .-> CI
```

| Layer | Components | Authority |
|---|---|---|
| Data | manifest (per release branch), UAT registry and approvers (on `main`), schemas | Authoritative; CODEOWNERS per owner |
| Engine | read-only Python validators; a git wrapper that can only read and that ignores local history overrides | Authoritative when run in CI |
| Enforcement | 7 workflows as required checks, rulesets, CODEOWNERS, `production` and `governance-records` environments | Authoritative |
| Evidence | hash-chained audit events, release certificate, traceability reports (JSON/Markdown/CSV) | Authoritative record |
| Developer safety | hooks, hook health check, clone consistency check | Advisory, never required |

Details: [architecture.md](architecture.md), [governance-enhancements.md](governance-enhancements.md).

### The core guarantee

Every release is proven commit by commit:

> **Production Release = Approved Feature Versions − Rejected Features − Foreign Test Artifacts**
> (+ the merges that assemble the release and governance-data commits, which carry no product code)

The proof works on commit sets, not branch names. It produces a certificate that lists every release commit
with the reason it is allowed. A separate checker re-verifies that certificate from git alone, so a defect in
the engine or an edited report cannot pass silently. Design: [release-integrity-verification.md](release-integrity-verification.md).

## 5. Recommended Controls

The full list is C-01 to C-48 in [governance-enhancements.md §5](governance-enhancements.md). The essential
controls:

| # | Control | Type | Stops |
|---|---|---|---|
| 1 | Branch-flow policy in PR Validation (`test`/`stage`/`RS-*` never into `feature/*`, RS or RP) | Preventive | The reverse merge, at PR time |
| 2 | Reverse-merge incident records (when, who, branch, commit, cleanup status) | Detective | Silent reverse merges, also with no hooks installed |
| 3 | Commit-bound, append-only UAT registry with an approver allow-list and segregation of duties | Preventive | Approvals for the wrong code, forged or self-granted approvals |
| 4 | Release manifest with approval metadata, checked against the registry; registry pin | Preventive | Releasing something other than what was approved |
| 5 | Commit-set release proof, rules 1–10: rejected and test content, contamination, cherry-picks, rebased copies, Stage deployment, manual merge resolution | Preventive | Failed-UAT, foreign and temporary code in a release |
| 6 | Release certificate with independent re-check (tampered, forged, incomplete, stale) | Detective | Engine defects, edited reports, a branch moved after the gate |
| 7 | Production-commit traceability: commit → release → feature → PR → UAT → authorised approver | Preventive | Any production change without a full chain |
| 8 | Pre-deployment re-validation against the current registry; deployed SHA = gated SHA | Preventive | Revocation or expiry between gate and deploy |
| 9 | Rulesets: no force push or deletion on shared and release branches; merge commits only | Preventive | History rewrites, squash or rebase merges |
| 10 | Trusted tooling: gates run scripts, schemas and approvers from the PR base | Preventive | A PR weakening the checks that judge it |
| 11 | Central ref policy and clone consistency check | Preventive / detective | Verdicts that depend on someone's clone |
| 12 | Central Governance Record workflow; local manual audit events refused | Preventive | Decisions that exist only on one laptop |
| 13 | Hash-chained audit, consolidated and kept 400 days | Detective | Missing or altered evidence |
| 14 | Hook health check (missing, disabled, outdated, corrupted, self-test) | Developer safety | Late discovery of a mistake |
| 15 | Safe recovery commands only; a repository scan keeps unsafe commands out | Corrective | Data loss during recovery |

## 6. Governance Workflow

```mermaid
sequenceDiagram
  participant Dev as Developer
  participant QA as test (QA)
  participant RS as RS-* / stage (UAT)
  participant UAT as UAT lead
  participant RM as Release manager
  participant Gate as Production Gate
  Dev->>QA: PR feature/* → test (PR Validation)
  RM->>RS: RS-YYYY-MM-DD from main + selected feature SHAs (Release Validation)
  UAT->>UAT: test on Stage
  UAT->>RM: registry PR: PASSED / FAILED for (feature, version, SHA)
  RM->>Gate: RP-YYYY-MM-DD from main + approved SHAs, manifest + pin
  Gate->>Gate: data checks, proof, certificate re-check, traceability
  Gate-->>RM: APPROVED or BLOCKED (with runbook reference)
  Gate->>Gate: environment approval → re-validate → deploy → final traceability
```

| Step | Who | Control | Blocks on |
|---|---|---|---|
| 1. Develop on `feature/*`, PR into `test` | Developer | PR Validation, hooks (advisory) | Shared-branch content in the feature |
| 2. Stage release `RS-YYYY-MM-DD` from selected SHAs → `stage` | Release manager | Release and Manifest Validation | Failed or unrecorded features, foreign content |
| 3. UAT on Stage; decision recorded in the registry by PR | UAT lead | UAT Validation, approver allow-list, append-only history, segregation of duties | Unauthorised, back-dated or self-approved decisions |
| 4. Production release `RP-YYYY-MM-DD` from approved SHAs; manifest with approval metadata and registry pin | Release manager | Production Gate | Any failure of rules 1–10, approval mismatch, untraceable commit |
| 5. Deployment approval, re-validation, deploy, final traceability | Environment reviewers | Deploy job | Approval expired or revoked, SHA mismatch |
| 6. Incident or recovery decision | Release manager | Governance Record workflow | — (recorded centrally) |

Full process: [release-process.md](release-process.md). Recovery for every blocking code:
[operations-runbook.md](operations-runbook.md).

## 7. Deployment Model

| Element | Model |
|---|---|
| Where controls run | GitHub Actions on GitHub-hosted or self-hosted runners; fresh clone with full history (`fetch-depth: 0`) for every decision |
| Gate | `Production Gate / gate` and `Release Validation / validate-release` are required status checks on `main`, `stage`, `RS-*` and `RP-*` |
| Production deployment | Deploy job runs only after the gate, behind the `production` environment (named reviewers). It re-validates against the current registry, deploys exactly the gated SHA through `deploy/deploy.sh` (client integration), then writes final traceability |
| Permissions | `contents: read` by default; job-scoped `pull-requests: read`, `deployments: write`, `actions: read`; no `pull_request_target`; credentials not persisted |
| Rollout | **Phase 0:** GHES sandbox run (M1): rulesets, environments, artifact v4, workflows. **Phase 1:** checks in report-only mode on one product team. **Phase 2:** required checks on `RP-*` and `main`. **Phase 3:** all teams, then `RS-*` and `stage` |
| Bootstrap | Gates use tooling from the PR base, so merge this change **before** making the gate required, or through one documented, audited approval. Never by disabling protection |
| Rollback | Export rulesets before changing them. Removing the required checks restores the previous process. The tooling is read-only and changes no history. A previous SHA can be re-deployed through `workflow_dispatch`, re-verified first |

Configuration: [branch-protection.md](branch-protection.md), [deploy/README.md](../deploy/README.md).

## 8. Operational Model

| Role | Owns | Day-to-day |
|---|---|---|
| Developers | feature branches | Never merge `test` into a feature; follow the recovery messages; optional `check_hooks.py` |
| UAT leads | `uat-registry.json` (CODEOWNERS) | One registry PR per decision, with evidence |
| Release managers | manifests, RS/RP branches, Governance Record entries | Assemble from SHAs, pin the registry, act on blocking codes |
| Security engineering | approver allow-list, schemas, scripts, `branch-protection.md` | Approver changes, review of governance code |
| Platform engineering | workflows, runners, deployment integration | Action and dependency updates, runner health |
| Environment reviewers | `production` and `governance-records` approvals | Approve deployments and governance records |

| Topic | Proposal |
|---|---|
| Support owner | **To be named by the client delivery lead** (CODEOWNERS already reflects the split above) |
| Effort (estimates, to be measured in the pilot) | Setup 3–5 person-days. Per release, release manager 15–30 min. Per UAT decision about 5 min. Support about 1–2 h/month |
| Incidents | Every block names its code and runbook entry (RB-01…RB-13). Recovery is additive: rebuild from the last clean commit, never force push |
| Evidence | Audit artifacts per run, consolidated by Audit Publish, kept 400 days; forward to the long-term archive or SIEM (RB-08) |
| Monitoring | Monthly review: admin bypasses (GHES audit log), approver list, blocked-release trends, action and dependency updates |
| Training | Developers: one page on reverse merges and recovery. UAT leads: registry entries. Release managers: process and runbook |
| Proof of operation | `python demo/run_acceptance.py` writes the evidence table: 245 of 247 tests pass, and the 2 remaining are the expected failures for the known gap G1 |

## 9. Limitations and Open Decisions

| Item | Status | Proposed next step |
|---|---|---|
| G1: `test` imported with an **edited** squash message, or a custom-message merge followed by a `test` reset | Open, known gap (tests mark it as expected to fail) | Content-level check (governance-enhancements §14); until then, PR review and UAT on the exact SHA |
| M1: not yet run on the client GHES | Open | Sandbox run before any rollout |
| M2: support owner, effort and rollback accepted | Open | Decision in the review |
| Approver identity is asserted in data | Open | API check that the registry PR reviewer equals the named approver |
| Audit chain head not anchored outside the repository | Open (T12) | Sign, or send to the SIEM at write time |
| Actions not pinned to SHAs; no hashed requirements lock | Open (T13) | Pin before go-live |
| Where release records live on shared branches (§15) | Decision needed | Choose in the review |
| Admin bypass of rulesets | Organisational | Empty bypass lists, `enforce_admins`, monthly review |

## 10. Decision Requested

Recommended model and its justification: [executive-recommendation.md](executive-recommendation.md) (hybrid).

1. Approve the updated architecture and the controls in §5.
2. Name the support owner and the environment reviewers.
3. Schedule the GHES sandbox run (Phase 0) and the pilot team (Phase 1).
4. Decide the open items in §9: G1 approach, records location, approver identity check.
