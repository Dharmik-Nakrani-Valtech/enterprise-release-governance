# Operations Runbook

Conventions: all commands run from the repository root on an up-to-date clone (`git fetch --prune origin`).
Before any corrective git action, **create a backup ref**; nothing in this runbook rewrites shared history.

```bash
git branch backup/$(git branch --show-current | tr '/' '-')-$(date +%Y%m%d%H%M%S)
```

---

## RB-01 PR blocked: `FORBIDDEN_BRANCH_FLOW` (e.g. PR `test -> feature/payment`)
1. Close the PR. Do not merge with admin override.
2. If the developer needs a fix from another feature, it must reach them via `main` after its own release.

## RB-02 `test` merged into a feature branch (Scenario A)
**Detection:** `TEST_MERGE_DETECTED` / `TEST_ARTIFACTS_PRESENT` in `PR Validation`; local `post-merge` warning;
release proof errors `REJECTED_CONTENT_INCLUDED`, `TEST_ARTIFACTS_INCLUDED`, `UNATTRIBUTED_COMMITS`.

**Case 1 - not pushed yet (local only):**
```bash
git branch backup/feature-payment-$(date +%Y%m%d%H%M%S)
git reset --keep ORIG_HEAD     # refuses if it would discard uncommitted work (unlike --hard)
```

**Case 2 - already pushed.** Do **not** force-push a shared branch, and do **not** rely on `git revert -m 1`
(the reverted commits stay in history, so the release proof keeps blocking them - see Scenario C).
Rebuild from the last approved SHA:
```bash
APPROVED=3f6c2a9d8e1b47c0a5d29e8f71b3c4d5e6f70812           # from uat-registry.json
git switch -c feature/payment-v2 "$APPROVED"
# list the developer's own commits made after the approval, excluding anything from test:
git log --no-merges --format='%h %s' "$APPROVED"..origin/feature/payment ^origin/test
git cherry-pick <own-commit-1> <own-commit-2>               # only the developer's own work
git push -u origin feature/payment-v2
```
Then: PR `feature/payment-v2 -> test`, new UAT entry (new version, new `commit_sha`, branch `feature/payment-v2`).
Mark the old branch read-only via ruleset or rename it to `archive/feature-payment-contaminated`.

**If the current release only needs the already-approved version:** nothing to fix - assemble the release from
the approved SHA (see release-process.md §3); the contaminated tip is never used.

## RB-03 Release blocked: `REJECTED_CONTENT_INCLUDED` / `TEST_ARTIFACTS_INCLUDED` / `UNATTRIBUTED_COMMITS`
1. Read `audit/out/release-validation.json` → `verification.findings` (lists SHAs and subjects).
2. Rebuild the release branch; never try to "clean" it with resets:
```bash
git switch -c release/RP-2026-12-01-r2 origin/main
git merge --no-ff -m "Release: PAYMENT 2.3.0"  <approved sha>
git merge --no-ff -m "Release: CUSTOMER 1.8.0" <approved sha>
# update release_branch in the manifest to release/RP-2026-12-01-r2 and commit it (governance-only commit)
python scripts/validate_release.py --verify-git --base-ref origin/main --release-ref HEAD
git push -u origin release/RP-2026-12-01-r2
```
3. Close the old PR, open a new one from the `-r2` branch. Record the action:
```bash
python scripts/create_audit_report.py --append audit/out/manual.jsonl --action RELEASE_REBUILT \
  --release-id RP-2026-12-01 --details '{"old":"release/RP-2026-12-01","new":"release/RP-2026-12-01-r2","ticket":"CHG-20261201"}'
```

## RB-04 `CONTAMINATED_APPROVAL` / `TEST_MERGE_IN_APPROVED` (Scenario C - cleanup conflict)
Situation: a developer reverted the `test` merge (often with conflicts, partially resolved) and UAT approved the
reverted tip. History still carries REPORTING and test commits, so the release is blocked.
1. Append a `REVOKED` registry entry for that version (`supersedes` the PASSED entry, `comments` with reason).
2. Recover with RB-02 Case 2 (rebuild from the last clean approved SHA + cherry-pick own commits).
3. New UAT run on the rebuilt branch; new PASSED entry with the new SHA.
4. Update the manifest version/SHA and revalidate.

## RB-05 `CHERRY_PICKED_FORBIDDEN_CHANGE`
A release commit has the same patch-id as a rejected/test-only commit. Remove the feature version containing it
from the release (rebuild per RB-03), investigate with the feature owner, and request re-UAT of a version that
does not contain the change.

## RB-06 Invalid / corrupt manifest or registry
- `LOAD:` errors (exit 2): file corrupt or duplicated keys. Restore from the last good revision through a PR:
  ```bash
  git restore --source=origin/main -- release-data/uat-registry.json   # working tree only, reviewable
  ```
- `HISTORY:` errors: an existing registry entry was edited/deleted. Restore the original entry and append a new
  one instead.
- `CONFLICT:` errors: two decisions disagree. The UAT lead appends an authoritative entry (later timestamp) or a
  `REVOKED` entry; never delete the conflicting one.

## RB-07 Missing hooks (Scenario D)
No action needed for release safety: all controls run in GitHub Actions. To restore developer convenience:
```bash
git config core.hooksPath hooks
chmod +x hooks/pre-push hooks/post-merge   # on Windows Git Bash this is not required
```

## RB-08 Audit failure / partial execution
**Detection:** exit code 3, `AUDIT FAILURE` annotation, `AUDIT_GAP` event from `audit-publish`, or
`integrity_ok: false`.
1. The gate failed closed - nothing was deployed. Confirm in the run summary.
2. For integrity failures: preserve the artifact, notify Security Engineering, do not re-run over it.
3. Re-run the workflow (`Re-run all jobs`). A new run produces a new, independent hash chain.
4. Archive: download `audit-report-<run_id>` and forward to the long-term store/SIEM per records policy
   (artifact retention maximum depends on your GHES configuration).

## RB-09 Emergency (Production incident needs a fix now)
There is no governance bypass. Use the hotfix path (release-process.md, Hotfix) with an expedited UAT entry.
If branch protection must be changed, it requires Security Engineering approval, is exported first (see
branch-protection.md), and is reverted immediately afterwards; record a `PROTECTION_CHANGE` audit event.

## RB-10 Shallow clone / missing refs (`REPOSITORY: shallow clone`, `REF: ... cannot be resolved`)
```bash
git fetch --unshallow origin || true
git fetch origin '+refs/heads/*:refs/remotes/origin/*'
```
In workflows ensure `actions/checkout` uses `fetch-depth: 0`.

---

## Scenario walkthroughs (command-level)

### Scenario A - accidental `test -> feature/payment`
```bash
python scripts/detect_test_merge.py --base origin/main --head origin/feature/payment --head-branch feature/payment
# exit 1: TEST_MERGE_DETECTED, TEST_ARTIFACTS_PRESENT, TEST_ONLY_COMMITS
python scripts/validate_release.py --verify-git --base-ref origin/main --release-ref origin/release/RP-2026-12-01
# exit 0 when assembled from approved SHAs - REPORTING proven absent
```

### Scenario B - Release Manager fresh clone
```bash
git clone https://github.example.com/example-org/enterprise-app.git rm-clone && cd rm-clone
pip install -r requirements.txt
python scripts/validate_release.py --verify-git      # defaults resolve origin/main, origin/release/*, origin/test
```
No hooks, no `.git/release-governance`, no local branches required.

### Scenario C - cleanup conflict
See RB-04. Expected: `CONTAMINATED_APPROVAL`, `TEST_MERGE_IN_APPROVED`, `RELEASE_BLOCKED` audit event.

### Scenario D - hooks removed
```bash
git config --unset core.hooksPath; rm -f .git/hooks/pre-push
git push origin feature/payment          # succeeds locally (no hook)
# PR Validation / Release Validation / Production Gate still fail on the server
```
