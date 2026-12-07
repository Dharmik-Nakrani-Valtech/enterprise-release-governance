# Release Process

## Roles
Developer · UAT Lead · Release Manager · Production Approver (see [architecture.md](architecture.md#5-governance-model)).

## The process

```
main ──> feature/*                         development
feature/* ──> test                         QA on the shared Test environment (all teams)
main + selected features ──> RS-YYYY-MM-DD ──> stage      Stage release - UAT runs on Stage
main + UAT-approved features ──> RP-YYYY-MM-DD ──> main   Production release
```

Branch names are exact and top-level: `RS-2026-11-19`, `RP-2026-12-01`, with an optional upper-case suffix for
a second release on the same day or a hotfix (`RP-2026-12-01-HF1`). `release_id` in the manifest equals the
branch name. `test`, `stage` and every `RS-*` branch are **shared**: they contain other teams' work and are never
merged into a feature, an `RS-*` or an `RP-*` branch.

## 1. Feature development
1. Branch from `main`: `git switch -c feature/payment origin/main`.
2. Keep current with `main` only: `git merge origin/main` (never `test`, `stage`, an `RS-*`/`RP-*` branch or
   another feature).
3. Open PR `feature/payment -> test`. `PR Validation` must pass. Merge with **merge commit** (a squash-merge
   into `test` is tolerated - reported as `SQUASH_DEPLOYMENT` - but loses the link from Test to the feature).

## 2. Stage release (Release Manager) - selecting features for UAT
1. Check the records against what is deployed (two repositories, RB-11):
   `python scripts/check_feature_records.py --repo . --registry release-data/uat-registry.json --base-ref origin/main`.
2. Every feature selected for Stage needs a registry entry for the exact commit, normally `PENDING`
   (UAT has not run yet). A `FAILED`/`REVOKED` feature or a feature without a record cannot be selected.
3. Assemble the RS branch from `main` with one `--no-ff` merge per selected commit - never a branch head:

```bash
git fetch --prune origin
git switch -c RS-2026-11-19 origin/main
git merge --no-ff -m "Stage release RS-2026-11-19: PAYMENT 2.3.0"  <commit_sha from the registry>
git merge --no-ff -m "Stage release RS-2026-11-19: CUSTOMER 1.8.0" <commit_sha from the registry>
```

4. Manifest: `release_id: RS-2026-11-19`, `release_branch: RS-2026-11-19`, `target_environment: stage`, the
   selected features under `approved_features` (decision `SELECTED_FOR_UAT`). Validate and push:

```bash
python scripts/validate_release.py --verify-git --base-ref origin/main --release-ref HEAD --expected-target stage
git push -u origin RS-2026-11-19
```

5. PR `RS-2026-11-19 -> stage` (1 approval). `Release Validation` and PR checks must pass. Deploy Stage.

> **Known process issue - release records on shared branches.** The manifest and registry live in
> `release-data/` on the release branch. A second RS branch that also commits `release-data/` conflicts with
> the first one on `stage`, and resolving the conflict on GitHub means merging `stage` into the RS branch,
> which the policy forbids. Until the records move out of the release branches (options in
> [governance-enhancements.md](governance-enhancements.md#15-release-records-on-shared-branches)), only one open
> RS branch at a time should carry `release-data/` changes; validate the others with `--manifest <file>`.

## 3. UAT on Stage
1. UAT runs on the Stage environment against the commits deployed by the RS branch.
2. The UAT lead records the decision in `release-data/uat-registry.json` with a **new** entry
   (never edit an existing one):

```json
{
  "entry_id": "UAT-0006",
  "feature_id": "PAYMENT",
  "version": "2.3.0",
  "branch": "feature/payment",
  "commit_sha": "<exact SHA deployed to Stage - the commit merged into the RS branch>",
  "status": "PASSED",
  "approver": { "id": "uat.lead.payments", "name": "Payments UAT Lead", "role": "UAT Lead" },
  "timestamp": "2026-11-20T15:45:00Z",
  "valid_until": "2027-02-20T00:00:00Z",
  "pull_requests": [101],
  "work_items": ["PAY-455"],
  "evidence": [ { "type": "test-report", "uri": "https://evidence.example.com/...", "sha256": "<digest>" } ]
}
```

   - `FAILED` / `REVOKED` entries require `comments`.
   - The approver must be listed in `release-data/uat-approvers.json` for this feature and active. The gate
     reads the allow-list from the PR **base**, so a new approver must be merged before they can approve.
   - Use the current time; a decision dated before the feature's latest recorded decision is rejected.
   - To withdraw an approval, append a `REVOKED` entry with `supersedes`.
3. Open a PR; `UAT Validation` enforces schema, conflicts, append-only history and that the PR author is not
   the approver. CODEOWNERS (`uat-leads`) must approve.

Finding the Stage-tested SHA: `git log -1 --format=%H <RS merge commit>^2`.

## 4. Production release (Release Manager)
1. Select only features reported `READY` by `check_feature_records.py`. A `PASSED` commit that never reached
   `stage` or an `RS-*` branch is blocked as `UNTESTED_APPROVAL`; a newer commit than the one tested is
   `APPROVED_NOT_DEPLOYED_AS_IS` (warning: decide whether to re-run UAT).
2. Assemble the RP branch from `main` with one `--no-ff` merge per **approved** commit. Never merge the RS
   branch or `stage` into the RP branch: they also carry the features that failed or are still pending.

```bash
git switch -c RP-2026-12-01 origin/main
git merge --no-ff -m "Release RP-2026-12-01: PAYMENT 2.3.0"  <approved commit_sha>
git merge --no-ff -m "Release RP-2026-12-01: CUSTOMER 1.8.0" <approved commit_sha>
```

3. Manifest: `release_id`/`release_branch: RP-2026-12-01`, `target_environment: production`, approved and
   rejected features, `change_ticket`, `created_by` (= your GitHub login; the gate checks it against the PR
   author), `uat_registry_sha256` (pin of the registry the release was approved against), and per approved
   feature an `approval` block copied from the registry's latest decision (`uat_entry_id`, `approved_by`,
   `approved_at`). The gate requires it and blocks any difference (`APPROVAL_MISMATCH`), so a decision that
   changed after planning - for example a revocation - cannot slip through. Validate and push:

```bash
python scripts/validate_release.py --verify-git --base-ref origin/main --release-ref HEAD \
  --expected-target production --require-registry-pin --require-approval-metadata
git push -u origin RP-2026-12-01
```

4. PR `RP-2026-12-01 -> main` (2 approvals, CODEOWNERS). `Production Gate / gate` must pass.
5. Merge with **merge commit**. `Production Gate` re-runs on the push to `main`; the `deploy` job waits for the
   `production` environment approval, re-checks against the newest registry and deploys the exact verified SHA.
6. Final traceability report and audit artifacts are published (`audit-publish`).
7. Tag the release: `git tag -s RP-2026-12-01 <main sha> && git push origin refs/tags/RP-2026-12-01`
   (the tag has the branch's name: always push it with the full `refs/tags/` path).

### Merge conflicts during assembly
A resolution that changes files beyond its parents is reported as `MANUAL_MERGE_RESOLUTION` - an error,
because `strict_merges` is on by default. Resolve conflicts *in the feature branch* (merge `main` into the
feature, redeploy to Test/Stage, re-run UAT) so the release merges stay mechanical.

## 5. After release
- Delete merged `RS-*`/`RP-*` branches only after the audit artifact is archived (once an RS branch is merged,
  `stage` keeps its history, which is what the gate uses as "tested on Stage").
- Rejected features stay out until a new `PASSED` entry for a new version exists.

## Hotfix
Hotfixes follow the same path at higher speed: `hotfix/<id>` from `main` → PR to `test` →
`RS-YYYY-MM-DD-HF1` → `stage` → expedited UAT entry → `RP-YYYY-MM-DD-HF1` → `main`.
The Stage step is not optional: the gate blocks a Production approval for a commit that never reached Stage
(`UNTESTED_APPROVAL`). There is no bypass path to `main`; an emergency follows RB-09.
