# Architecture - Enterprise Release Governance

## 1. Problem Statement

Stage and Production releases are assembled from selected `feature/*` branches. All features are
merged into a shared `test` branch for UAT. When a developer accidentally merges `test -> feature/payment`,
the payment branch inherits **everything** on `test`:

| Inherited content                        | Risk                                      |
| ---------------------------------------- | ----------------------------------------- |
| Failed-UAT features (e.g. `REPORTING`) | Defective functionality in Production     |
| Other teams' work in progress            | Unreviewed, unapproved code               |
| Temporary test code (debug flags, stubs) | Security and stability exposure           |
| Foreign commits                          | Loss of release integrity and audit trail |

**Requirement:** `REPORTING` must never reach Production, even after the accidental merge, and the
guarantee must hold regardless of local hooks, workstation, clone state or merge method (CLI or GitHub UI).

## 2. Current Process

```
main ──┬── feature/payment ───┐
       ├── feature/customer ──┼──> test (UAT) ──> manual selection ──> stage ──> main/Production
       └── feature/reporting ─┘
```

Weaknesses:

- Selection of "approved" features is informal (spreadsheets, chat, memory).
- Nothing binds a UAT approval to an exact commit; a branch can change after approval.
- Release content is not verified at the commit level, so contamination is invisible.
- Controls, where present, are local Git hooks: bypassable (`--no-verify`), absent on fresh clones, and
  never executed for GitHub UI merges.

## 3. Target Architecture

See [`diagrams/architecture.mmd`](../diagrams/architecture.mmd).

| Layer       | Component                                                                        | Authority                                   |
| ----------- | -------------------------------------------------------------------------------- | ------------------------------------------- |
| Data        | `release-data/release-manifest.yaml` - what a release contains                 | Authoritative, CODEOWNERS: release managers |
| Data        | `release-data/uat-registry.json` - append-only UAT ledger bound to commit SHAs | Authoritative, CODEOWNERS: UAT leads        |
| Data        | `release-data/uat-approvers.json` - who may record UAT decisions, per feature  | Authoritative, CODEOWNERS: Security         |
| Data        | `schemas/*.schema.json` - contracts for both files                             | Authoritative                               |
| Engine      | `scripts/*.py` - deterministic, read-only validators                           | Authoritative when run in CI                |
| Enforcement | GitHub Actions workflows as **required status checks**                     | Authoritative                               |
| Enforcement | Branch protection / rulesets, CODEOWNERS, `production` environment reviewers   | Authoritative                               |
| Convenience | `.githooks/pre-push`, `.githooks/post-merge`                                         | Advisory only                               |
| Evidence    | Hash-chained JSONL audit events, consolidated reports, traceability reports      | Authoritative record                        |

Design principles:

1. **Centralised:** every critical decision is made on a fresh GitHub-hosted (or self-hosted) runner with
   `fetch-depth: 0`. No local state is trusted.
2. **Commit-bound approval:** UAT approves a `(feature, version, commit_sha)` tuple, not a branch.
3. **Prove, don't trust:** the release branch is verified by set arithmetic over commit graphs
   (see section 6), not by reading branch names or commit messages.
4. **Fail closed:** missing refs, shallow clones, unreadable data, ambiguous approvals and audit write
   failures all block.
5. **Read-only tooling:** `GitRepo` only permits allow-listed non-mutating git sub-commands.

## 4. Control Framework

| ID   | Control                                                                                            | Type                 | Implementation                                                                      | Bypassable by developer? |
| ---- | -------------------------------------------------------------------------------------------------- | -------------------- | ----------------------------------------------------------------------------------- | ------------------------ |
| C-01 | Branch-flow policy (`test`/`stage`/`RS[0-9]*` into a feature or release branch forbidden; `stage` accepts `RS[0-9]*` only, `main` accepts `RP[0-9]*` only) | Preventive           | `detect_test_merge.py --check-branches` in `pr-validation`, `production-gate` | No (required check)      |
| C-02 | Test-merge detection in PR commits                                                                 | Detective/Preventive | `detect_test_merge.py --base --head`                                              | No                       |
| C-03 | Manifest schema and semantic validation                                                            | Preventive           | `validate_manifest.py`                                                            | No                       |
| C-04 | UAT registry validation, conflicts, append-only, SoD                                               | Preventive           | `validate_uat_registry.py --baseline --submitter`                                 | No                       |
| C-05 | Manifest <-> registry cross-validation                                                             | Preventive           | `validate_release.py`                                                             | No                       |
| C-06 | Commit-set release proof                                                                           | Preventive           | `verify_release_contents.py` via `validate_release.py --verify-git`             | No                       |
| C-07 | Cherry-pick detection of rejected code                                                             | Detective/Preventive | `git patch-id --stable` fingerprints                                              | No                       |
| C-08 | Traceability completeness                                                                          | Preventive           | `build_traceability.py`                                                           | No                       |
| C-09 | Tamper-evident audit                                                                               | Detective            | `AuditLogger` hash chain, `create_audit_report.py`                              | No                       |
| C-10 | Two-person rule on main, CODEOWNERS on data                                                        | Preventive           | Branch protection                                                                   | No                       |
| C-11 | Deployment approval                                                                                | Preventive           | `production` environment reviewers                                                | No                       |
| C-12 | Developer safety control: local early warning, hook health check, local hook audit (never a governance control) | Advisory             | `.githooks/`, `check_hooks.py`                                                        | Yes - by design          |
| C-13 | Pending-UAT / unselected features are excluded content | Preventive | `validate_release.py` decision table | No |
| C-14 | Approver allow-list per feature (`uat-approvers.json`, owned by Security) | Preventive | `--approvers` | No |
| C-15 | Back-dated UAT decisions rejected (per feature) | Preventive | `validate_uat_registry.py --baseline` | No |
| C-16 | Registry pin mandatory for production | Preventive | `--require-registry-pin` in `production-gate` | No |
| C-17 | Pre-deployment re-verification + deployed SHA == gated SHA | Preventive | `production-gate` deploy job | No |
| C-18 | Trusted tooling: gates run validators from the PR base, not the PR | Preventive | `production-gate`, `release-validation` | No |
| C-19 | Two-repository record reconciliation (missing/incomplete/orphan/rewritten/untested records) | Detective | `check_feature_records.py` | No |
| C-20 | Repository configuration guards (CODEOWNERS paths, hook path, strict sample data) | Detective | `tests/test_governance_hardening.py` | No |

C-13 to C-20 were added after the technical review; rationale and evidence in
[governance-enhancements.md](governance-enhancements.md).

## 5. Governance Model

| Role                 | Responsibilities                                               | Owns                                     |
| -------------------- | -------------------------------------------------------------- | ---------------------------------------- |
| Developer            | Feature work, PRs into `test`, never merges `test` back    | `feature/*`                            |
| UAT Lead             | Executes UAT, records PASSED/FAILED/REVOKED with evidence      | `uat-registry.json`                    |
| Release Manager      | Assembles `RS[0-9]*` (selected) and `RP[0-9]*` (UAT-approved) from exact SHAs, maintains manifest | `release-manifest.yaml`, `RS[0-9]*`, `RP[0-9]*` |
| Security Engineering | Owns schemas, scripts, workflows, branch protection            | `schemas/`, `scripts/`, `.github/` |
| Production Approver  | Approves the `production` environment deployment             | GitHub Environment                       |

Segregation of duties enforced in code:

- A release creator (`manifest.created_by`) cannot be the UAT approver of any included feature.
- A UAT decision must name an active approver from the allow-list who is authorised for that feature; UAT
  leads cannot edit the allow-list (Security Engineering owns it).
- A PR author cannot add a registry entry naming themselves as approver.
- `main` requires two approvals plus CODEOWNERS.

## 6. Data Flow

```
UAT execution ──> UAT lead PR ──> uat-registry.json (append-only, validated)
                                         │
Release manager ──> RP[0-9]* (merge --no-ff <approved sha>) + release-manifest.yaml
                                         │
                       validate_release.py --verify-git
                       ├── validate_manifest   (schema, conflicts)
                       ├── validate_registry   (schema, conflicts)
                       ├── cross_validate      (exists, PASSED, SHA match, SoD, expiry)
                       └── verify_release_contents (commit-set proof)
                                         │
                      audit JSONL ──> create_audit_report ──> artifact (400 d) ──> SIEM/archive
                                         │
                      build_traceability ──> traceability report
```

### Release Verification Algorithm

All sets exclude commits already on base `B` (`main`). "Shared branches" are `test`, `stage` and every `RS[0-9]*`
branch other than the one being validated.

```
A_f     = rev-list(approved_sha_f) - B                         per approved feature
FP(x)   = first-parent chain of x                              "owned" commits
F       = rev-list(rejected tips) - B - approved SHAs
          ∪ { c ∈ A_f ∩ FP(rejected) : c ∉ FP(approved_f) }    contamination
T       = merges on FP(shared) ∪ direct non-merge commits on FP(shared) belonging to no known feature
Allowed = ⋃A_f − F − T
R       = rev-list(release) − B
G       = non-merge commits in R changing ONLY release-manifest.yaml, uat-registry.json, uat-approvers.json
M       = merges in R − Allowed whose parents ⊆ Allowed ∪ M ∪ G ∪ B and whose tree equals an automatic
          re-merge of its parents (strict_merges, default on)
S       = commits on stage or any RS[0-9]* branch (what was deployed to Stage)

ACCEPT ⇔ ∀f approved_sha_f ⊑ release        (completeness)
       ∧ R ∩ F = ∅ ∧ R ∩ T = ∅
       ∧ ∀f A_f ∩ (F ∪ T) = ∅               (approved versions are clean)
       ∧ ∀f no commit in A_f − T is a merge of a shared branch or a default-message squash of one (by message)
       ∧ R − Allowed − M − G = ∅             (no unknown commit)
       ∧ patch-id(R) ∩ patch-id(F ∪ T_direct) = ∅   (T_direct squash copies of an approved feature excepted)
       ∧ production only: ∀f approved_sha_f ∈ S      (the approved commit was tested on Stage)
⇒  R = Allowed ∪ M ∪ G
```

The conclusion `Production = Approved − Rejected − Foreign Test Artifacts` holds **as long as shared-branch
content keeps its commit identity**. Content re-created under a new identity inside an approved SHA (squash
with an edited message, hand copy, merge with a custom message after `test` was reset) is not detected by these
rules; see [governance-enhancements.md §14](governance-enhancements.md#14-content-level-check-design).

`G` exists so the release manager can commit the manifest on the release branch. A commit that touches any
other path - including another file under `release-data/` - is not in `G` and blocks as unattributed.

The report records `release_digest == expected_digest` (SHA-256 over the sorted commit sets) as
machine-checkable evidence of the equality.

Why this survives the accidental merge: the UAT approval for `PAYMENT 2.3.0` names the commit *before* the
`test` merge. A correctly assembled release merges that SHA; the contaminated tip is never needed. If anyone
assembles from the contaminated tip, `R` contains `REPORTING` commits (`F`), test merge commits (`T`) and the
bad merge itself (unattributed) - three independent reasons to block.

## 7. Release Flow

See [`diagrams/release-flow.mmd`](../diagrams/release-flow.mmd) and [release-process.md](release-process.md).
Key rules:

- Merges into `test`, `RS[0-9]*`, `RP[0-9]*`, `stage` and `main` use **merge commits** (no squash, no rebase), so commit identity
  - and therefore the proof - is preserved.
- `RSDDMMYYYY` is created from `main` and receives `git merge --no-ff <commit_sha>` per feature selected for UAT;
  PR `RS[0-9]* -> stage`. UAT runs on Stage.
- `RPDDMMYYYY` is created from `main` and receives `git merge --no-ff <approved commit_sha>` per feature that
  passed UAT on Stage; PR `RP[0-9]* -> main`; `production-gate` runs on the PR and again on the merge commit.

## 8. Failure Handling

Every failure mode has a detection point, a blocking behaviour and a recovery procedure; see
[failure-analysis.md](failure-analysis.md) and [operations-runbook.md](operations-runbook.md).
Exit codes are uniform: `0` pass, `1` validation failure, `2` data/infrastructure error, `3` audit failure.

## 9. Security Considerations

Summary (full review in [security-review.md](security-review.md)):

- Workflows use `pull_request` (not `pull_request_target`), `contents: read`, `persist-credentials: false`.
- Untrusted values (branch names, PR titles) are passed via `env:` only - no `${{ }}` inside `run:` scripts.
- The engine cannot mutate repositories (allow-listed git commands).
- No destructive git operations in tooling or procedures; `reset --keep`, `revert`, new branches and
  `--force-with-lease` (only for private branches) replace `reset --hard`, `clean -fd` and `push --force`.
- Audit events are hash-chained: an edit, deletion or reordering of individual events is detected. Someone who
  can rewrite the whole file can also recompute the whole chain, so the chain is tamper-evident only against
  the head digest stored elsewhere (uploaded artifact, SIEM). Anchoring the head digest is an open item.
- Pin third-party actions to full commit SHAs in production (tags shown for readability).

## 10. Known Limitations (stated honestly)

- Assumes merge commits into `test`. If `test` is fast-forwarded to a feature, that feature's commits appear on
  `test`'s first-parent chain; they are still attributed correctly because approved/rejected SHAs are excluded
  from `T_direct`, but enforce "merge commit only" on `test` to keep detection crisp.
- Ownership is inferred from first-parent chains. Sub-branches of a rejected feature that were merged into it
  (non-first-parent) and then into an approved feature are caught by the *unattributed* rule only if they
  are not part of the approved SHA; UAT approvals of contaminated SHAs are separately blocked by
  `TEST_MERGE_IN_APPROVED` when they arrived via `test`.
- Patch-id detection catches exact cherry-picks; a manually re-typed change is caught by the unattributed rule
  only if it lives outside an approved SHA.
- GitHub Enterprise Server feature availability (rulesets with "allowed merge methods", artifact actions v4)
  depends on your GHES version - verify against your instance.
