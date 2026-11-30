# Release Process

## Roles
Developer · UAT Lead · Release Manager · Production Approver (see [architecture.md](architecture.md#5-governance-model)).

## 1. Feature development
1. Branch from `main`: `git switch -c feature/payment origin/main`.
2. Keep current with `main` only: `git merge origin/main` (never `test`, `stage`, `release/*` or another feature).
3. Open PR `feature/payment -> test`. `PR Validation` must pass. Merge with **merge commit**.

## 2. UAT
1. UAT runs on the `test` environment.
2. The UAT lead records the decision in `release-data/uat-registry.json` with a **new** entry
   (never edit an existing one):

```json
{
  "entry_id": "UAT-0006",
  "feature_id": "PAYMENT",
  "version": "2.3.0",
  "branch": "feature/payment",
  "commit_sha": "<exact SHA that was tested - the feature branch tip merged into test>",
  "status": "PASSED",
  "approver": { "id": "uat.lead.payments", "name": "Payments UAT Lead", "role": "UAT Lead" },
  "timestamp": "2026-11-20T15:45:00Z",
  "valid_until": "2027-02-20T00:00:00Z",
  "pull_requests": [101],
  "evidence": [ { "type": "test-report", "uri": "https://evidence.example.com/...", "sha256": "<digest>" } ]
}
```

   - `FAILED` / `REVOKED` entries require `comments`.
   - To withdraw an approval, append a `REVOKED` entry with `supersedes`.
3. Open a PR; `UAT Validation` enforces schema, conflicts, append-only history and that the PR author is not
   the approver. CODEOWNERS (`uat-leads`) must approve.

Finding the tested SHA: `git log -1 --format=%H <test-merge-commit>^2` returns the feature commit merged into
`test` by that merge.

## 3. Release assembly (Release Manager)

```bash
git fetch --prune origin
git switch -c release/RP-2026-12-01 origin/main

# One --no-ff merge per approved feature, using the UAT-approved SHA - never the branch head
git merge --no-ff -m "Release RP-2026-12-01: PAYMENT 2.3.0"  3f6c2a9d8e1b47c0a5d29e8f71b3c4d5e6f70812
git merge --no-ff -m "Release RP-2026-12-01: CUSTOMER 1.8.0" 9a1b2c3d4e5f60718293a4b5c6d7e8f901234567
```

Update `release-data/release-manifest.yaml` on the release branch (approved and rejected features, change
ticket, `created_by`). Validate locally before pushing:

```bash
python scripts/validate_release.py --verify-git --base-ref origin/main --release-ref HEAD
git push -u origin release/RP-2026-12-01
```

`Release Validation` runs on the push.

### Merge conflicts during assembly
Resolve them on the release branch in the merge commit. A resolution that changes files beyond its parents
is reported as `MANUAL_MERGE_RESOLUTION` (warning; an error with `strict_merges: true`). Recommended for
production: resolve conflicts *in the feature branch* (merge `main` into the feature, re-UAT) so the
release merges stay mechanical.

## 4. Stage
1. PR `release/RP-2026-12-01 -> stage` (1 approval). `Release Validation` + PR checks must pass.
2. Deploy to Stage, run smoke/regression tests.

## 5. Production
1. PR `release/RP-2026-12-01 -> main` (2 approvals, CODEOWNERS). `Production Gate / gate` must pass.
2. Merge with **merge commit**.
3. `Production Gate` re-runs on the push to `main`, then the `deploy` job waits for the `production`
   environment approval and deploys the exact verified SHA.
4. Final traceability report and audit artifacts are published (`audit-publish`).
5. Tag the release: `git tag -s RP-2026-12-01 <main sha> && git push origin RP-2026-12-01`.

## 6. After release
- Delete merged `release/*` only after the audit artifact is archived.
- Rejected features stay out until a new UAT `PASSED` entry for a new version exists.

## Hotfix
Hotfixes follow the same path at higher speed: `feature/hotfix-<id>` from `main` → PR to `test` → expedited UAT
entry → `release/RP-YYYY-MM-DD-HF1` with its own manifest → `stage` (optional per change policy) → `main`.
There is no bypass path to `main`.
