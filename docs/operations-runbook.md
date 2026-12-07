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
**Detection:** `TEST_MERGE_DETECTED` / `TEST_ARTIFACTS_PRESENT` / `TEST_SQUASH_DETECTED` in `PR Validation`
(hooks not needed); local `pre-push` / `post-merge` warning when hooks are installed; release check errors
`REJECTED_CONTENT_INCLUDED`, `TEST_ARTIFACTS_INCLUDED`, `UNATTRIBUTED_COMMITS`.

**Incident record.** Every detection writes a `REVERSE_MERGE_DETECTED` audit event and a `reverse_merges` entry in
the report (`detect_test_merge.py --output`, `validate_release.py --output`):

| Field | Meaning |
|---|---|
| `merged_at`, `committed_at`, `detected_at` | when the merge was made / committed / found |
| `merged_by`, `committed_by`, `detected_by` | who made the merge (commit author and committer) / which CI actor or hook user found it |
| `branch`, `shared_branch` | the branch that received the merge, and `test` / `stage` / `RS-*` it came from |
| `commit`, `shared_parent`, `subject` | the merge (or squash) commit and its shared-branch parent |
| `cleanup.status` | `NOT_STARTED`, `REVERTED`, `REVERTED_WITH_CONFLICT` (see RB-04) |

`merged_by` comes from the commit (the developer's git config), not from GitHub authentication; for pushed
commits, the GitHub audit log of the push is the authenticated record.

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
Then: PR `feature/payment-v2 -> test` (QA), deploy to Stage through the next `RS-*` branch, UAT on Stage, new
UAT entry (new version, new `commit_sha`, branch `feature/payment-v2`).
Mark the old branch read-only via ruleset or rename it to `archive/feature-payment-contaminated`.

**If the current release only needs the already-approved version:** nothing to fix - assemble the release from
the approved SHA (see release-process.md §3); the contaminated tip is never used.

## RB-03 Release blocked: `REJECTED_CONTENT_INCLUDED` / `TEST_ARTIFACTS_INCLUDED` / `UNATTRIBUTED_COMMITS`
1. Read `audit/out/release-validation.json` → `verification.findings` (lists SHAs and subjects).
2. Rebuild the release branch; never try to "clean" it with resets:
```bash
git switch -c RP-2026-12-01-R2 origin/main          # suffix in upper case: RP-YYYY-MM-DD[-SUFFIX]
git merge --no-ff -m "Release: PAYMENT 2.3.0"  <approved sha>
git merge --no-ff -m "Release: CUSTOMER 1.8.0" <approved sha>
# set release_id AND release_branch in the manifest to RP-2026-12-01-R2 (they must be equal), commit it
# (governance-only commit)
python scripts/validate_release.py --verify-git --base-ref origin/main --release-ref HEAD --expected-target production
git push -u origin RP-2026-12-01-R2
```
3. Close the old PR, open a new one from the `-R2` branch. Record the action:
```bash
# Central record (Task 7): never a local file - other clones, CI and the auditor must see it.
gh workflow run governance-record.yml --ref main -f action=RELEASE_REBUILT -f release_id=RP-2026-12-01 \
  -f details='{"old":"RP-2026-12-01","new":"RP-2026-12-01-R2","ticket":"CHG-20261201"}'
```

## RB-04 `CONTAMINATED_APPROVAL` / `TEST_MERGE_IN_APPROVED` (Scenario C - cleanup incomplete or conflicted)
Situation: a reverse merge is inside an approved feature and its cleanup is not complete. The report's
`reverse_merges[].cleanup.status` says how far the cleanup got:

| Status | What happened | Why the release stays blocked |
|---|---|---|
| `NOT_STARTED` | nothing was done, or files were deleted by hand | the other team's commits and the merge are in the history |
| `REVERTED` | `git revert -m 1 <merge>` applied cleanly | the content is gone but the commits remain; a later merge of the shared branch silently drops them ("revert of the revert" trap) |
| `REVERTED_WITH_CONFLICT` | the revert conflicted and was resolved by hand; `paths_not_restored` lists files that do not match the pre-merge state | shared-branch content may still be in the files, and the commits remain |

A cleanup is complete only when the release no longer contains the merge: the feature is rebuilt from its last
clean commit. Steps (the same for all three statuses):
1. Append a `REVOKED` registry entry for the approved version (`supersedes` the PASSED entry, `comments` with
   the incident commit and status).
2. Rebuild with RB-02 Case 2: branch from the last clean approved SHA and cherry-pick only the developer's own
   commits. Leave out commits that edited files from the shared branch (in a conflict cleanup, those are
   usually the reason for the conflict); redo that work on the clean branch if it is really needed.
3. QA on `test`, deploy to Stage through an `RS-*` branch, new UAT run, new PASSED entry with the new SHA.
4. Update the manifest (version, branch, `approval` block) and revalidate; `reverse_merges` must be empty.
5. Record the recovery:
```bash
gh workflow run governance-record.yml --ref main -f action=RECOVERY_COMPLETED -f release_id=RP-2026-12-01 \
  -f details='{"incident":"<merge sha>","cleanup":"REVERTED_WITH_CONFLICT","rebuilt":"<new sha>"}'
```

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

## RB-07 Missing, broken or wrongly installed hooks (Scenario D)
No action needed for release safety: all controls run in GitHub Actions; hooks are developer safety
controls. To restore the developer's safety net:
```bash
python scripts/check_hooks.py --self-test          # names the problem and prints the fix
git config core.hooksPath .githooks                # HOOKS_NOT_INSTALLED / HOOKS_DISABLED / INCORRECT_HOOKS_PATH
git config --global --unset core.hooksPath         # only if the report says it is set in ~/.gitconfig
chmod +x .githooks/pre-push .githooks/post-merge   # HOOK_NOT_EXECUTABLE (not needed on Windows Git Bash)
git diff origin/main -- .githooks/                 # HOOK_MODIFIED / HOOK_CORRUPTED: inspect, then restore:
git restore --source=origin/main -- .githooks/
git merge origin/main                              # HOOK_OUTDATED: brings the current hook version
```
Release managers can ask a developer for the `check_hooks.py --json` output; it is advisory and never
release evidence.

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

**A local result differs from CI, or from a colleague's clone** (Task 7). Run the clone check first:
```bash
python scripts/check_clone_state.py --repo .     # CONSISTENT, or the findings with their fix
git fetch --prune origin                          # STALE_REF / REF_NOT_FETCHED / PRUNABLE_REF
```
Short branch names (`test`, `RS-*`, `RP-...`) always mean `origin/<name>`. Local branches with those names are
ignored, so a local verdict can only differ if the clone is stale, or governance data or audit events exist only
locally (`LOCAL_GOVERNANCE_DATA`, `LOCAL_AUDIT_EVENT`). Compare `central_state_digest` between two clones: equal means
the same central state. See [multi-repository-support.md](multi-repository-support.md).

---

## RB-11 Feature records missing or incomplete (`check_feature_records.py`)
Run before assembling a release (release owner, against a full clone of the application repository):
```bash
python scripts/check_feature_records.py --repo ../enterprise-app --registry release-data/uat-registry.json \
    --manifest release-data/release-manifest.yaml --base-ref origin/main --output audit/out/feature-records.json
```
| Finding | Action |
|---|---|
| `MISSING_RECORD` | UAT lead records a decision (PENDING at least) through a registry PR |
| `INCOMPLETE_RECORD` | Add `pull_requests` / `work_items` / evidence in a **new** entry (registry is append-only) |
| `ORPHAN_RECORD` | Wrong repository or SHA typo: record a corrected entry; never edit the old one |
| `REWRITTEN_HISTORY` | Branch was force-pushed after approval: re-UAT the new commit |
| `UNTESTED_APPROVAL` | The approved commit never ran in Test: deploy it to Test and re-UAT |
| `CONTAMINATED_APPROVAL` | Approval covers `test` content: RB-04 |
| `POST_APPROVAL_CHANGES` (warning) | Release the approved SHA, or re-UAT the newer commits |

## RB-12 Registry pin (`INTEGRITY:`)
The production manifest must pin the registry revision it was approved against. After **reviewing** the
registry change:
```bash
shasum -a 256 release-data/uat-registry.json        # Windows: certutil -hashfile release-data\uat-registry.json SHA256
# set uat_registry_sha256 in release-data/release-manifest.yaml and commit both on the release branch
```

## RB-13 Approver changes (`APPROVER:`)
Security Engineering edits `release-data/uat-approvers.json` by PR (CODEOWNERS). Leavers: set
`"active": false` (their past decisions remain valid). To withdraw a past decision, the current UAT lead
appends a `REVOKED` entry. Never delete approvers that appear in the registry.

## Scenario walkthroughs (command-level)

### Scenario A - accidental `test -> feature/payment`
```bash
python scripts/detect_test_merge.py --base origin/main --head origin/feature/payment --head-branch feature/payment
# exit 1: TEST_MERGE_DETECTED, TEST_ARTIFACTS_PRESENT, TEST_ONLY_COMMITS
python scripts/validate_release.py --verify-git --base-ref origin/main --release-ref origin/RP-2026-12-01
# exit 0 when assembled from approved SHAs - REPORTING proven absent
```

### Scenario B - Release Manager fresh clone
```bash
git clone https://github.example.com/example-org/enterprise-app.git rm-clone && cd rm-clone
pip install -r requirements.txt
python scripts/validate_release.py --verify-git      # defaults resolve origin/main, origin/test, origin/stage, origin/RS-*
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
