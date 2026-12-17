# Failure Analysis

## Task 8 - Failure Mode Analysis

These rules hold throughout:
- **Hooks are developer safety only.** Every failure below that the production release depends on is
  caught centrally, in the required checks (PR Validation, Release Validation, Production Gate), from a
  fresh CI clone.
- **Every failure fails closed.** Exit code `1` means the release is blocked; `2` is a data or
  infrastructure error, also blocked.
- `RB-xx` points to [operations-runbook.md](operations-runbook.md). A blocked report carries the same
  reference in `recovery`.

| Failure | Detection | Prevention | Recovery |
|---|---|---|---|
| **Hook missing** (fresh clone never installed hooks, `.githooks/pre-push` deleted) | Locally: `check_hooks.py` reports `HOOKS_NOT_INSTALLED` / `HOOK_MISSING`. Centrally (authoritative): PR Validation detects the `test → feature/*` merge with no hook at all (`TEST_MERGE_DETECTED`, `REVERSE_MERGE_DETECTED` incident); the release proof blocks it again (`TEST_MERGE_IN_APPROVED`) | Onboarding runs `git config core.hooksPath .githooks` + `check_hooks.py`; no workflow depends on hooks (tested) | RB-07: install, re-run `check_hooks.py`; if the merge was already pushed, RB-02 |
| **Hook disabled** (`core.hooksPath=/dev/null` or empty, hook renamed, `git push --no-verify`) | `HOOKS_DISABLED`, `HOOK_DISABLED`, `MULTIPLE_HOOKS_PATHS` (shows which config scope); `--no-verify` cannot be seen locally, so it is caught only by the central checks, exactly as for a missing hook | Same as missing; server-side rulesets require the checks, so a disabled hook changes nothing for Production | RB-07: `git config --unset core.hooksPath` in the reported scope, reinstall; RB-02 if pushed |
| **Hook outdated** (old checkout, copied hooks from an earlier version) | `HOOK_OUTDATED` (version header vs `.githooks/hooks.lock.json` read from `origin/main` first), `COPY_INSTALL` for copied hooks, `LOCK_STALE` | Hooks run from the repository (`core.hooksPath`), so `git pull` updates them; the lock is generated (`--write-lock`) and checked in CI (`--verify-lock`) | RB-07: `git pull`, use `core.hooksPath` instead of copies, `check_hooks.py --self-test` |
| **Hook corrupted** (edited, truncated, wrong line endings, not executable, broken symlink) | `HOOK_MODIFIED` / `HOOK_CORRUPTED` (sha256 vs lock), `HOOK_NOT_EXECUTABLE`, `BROKEN_SYMLINK`; `--self-test` proves in a temporary repository that the installed hook still blocks (`SELF_TEST_FAILED`) | `.gitattributes` pins LF for hooks; executable bit tracked in git (tested); CODEOWNERS on `.githooks/` | RB-07: `git diff origin/main -- .githooks/`, `git stash push -- .githooks/` (recoverable), `git restore --source=origin/main -- .githooks/`, re-run `--self-test` |
| **Fresh clone** (CI runner, new laptop, release manager re-clones) | Nothing local is needed: all governance state is in git (manifest, registry, approvers, lock) and in the server's refs. Fail closed when it is not there: `REPOSITORY: shallow clone`, `REF: ... cannot be resolved`, `CLONE_SHALLOW`; `check_clone_state.py` reports a clone that is stale or holds local-only data | Short branch names resolve to `origin/*` only (Task 7), so a fresh clone and an old clone reach the same verdict; workflows use `fetch-depth: 0` | RB-10: `git fetch --unshallow`, `git fetch --prune origin`; compare `central_state_digest` with a colleague's clone |
| **Force push** of a feature branch | The approved SHA stays releasable: UAT required it on Stage, so it stays reachable through `RS[0-9]*`/`stage`. A release built from the rewritten tip is blocked (`UNATTRIBUTED_COMMITS`); `check_feature_records.py` reports `REWRITTEN_HISTORY`; an approved SHA that is gone fails closed (`MISSING_COMMIT`) | Feature branches may be rewritten by their owner; approvals bind to SHAs, not branch names | Release the approved SHA, or re-run UAT on the new commit (new registry entry) |
| **Force push** of `test`, `stage`, `RS[0-9]*`, `RP[0-9]*`, `main` | Stage evidence removed: `UNTESTED_APPROVAL`. `test` reset after a merge: the message-based check (`TEST_MERGE_IN_APPROVED`) still finds the merge in the feature. RP moved after the gate: the gate re-runs on the new head, `CERT_STALE`, and the deploy job refuses a tree that is not the gated SHA. Registry history rewritten: `HISTORY:` (append-only vs the base) | Rulesets: block force push and deletion on `main`, `test`, `stage`, `RS[0-9]*`, `RP[0-9]*` (`branch-protection.md`); must be enabled on GHES (M1) | Never answer a force push with another force push. Push the last good SHA (audit artifact, or reflog of a clone) to `restore/<branch>-<date>`; an admin restores the protected branch through a reviewed, time-boxed ruleset bypass, recorded with the Governance Record workflow; re-run the release on Stage if evidence was lost |
| **Squash merge** | `test` squashed into a feature, default message: `TEST_SQUASH_DETECTED` (PR) and `TEST_MERGE_IN_APPROVED` (release). Squash of a feature **into `test`**: allowed, `SQUASH_DEPLOYMENT` warning (its patch equals the approved feature). Squash of a feature into `RS[0-9]*`/`RP[0-9]*`, or of RP into `main`: new SHA ≠ approved SHA, so `UNTESTED_APPROVAL` / `UNATTRIBUTED_COMMITS` / `UNTRACEABLE_COMMITS` | Rulesets allow **merge commits only** on `main`, `stage`, `RS[0-9]*`, `RP[0-9]*`; `required_linear_history` stays off | RB-02 / RB-04: rebuild the feature from its last clean commit, re-UAT. **Open (G1):** `test` squashed with an **edited** message is not detected |
| **Cherry pick** | Of a rejected / failed-UAT commit or a `test`-only commit: `CHERRY_PICKED_FORBIDDEN_CHANGE` (patch-id). Of another team's commit that reached `test` (not in this release): `FOREIGN_CHANGE_COPIED` (patch-id + the owner named by the merge into `test`, **new in Task 8**). Approved commit cherry-picked into the release instead of merged: new SHA, so `UNATTRIBUTED_COMMITS` + `MISSING_APPROVED_FEATURE` | Releases are assembled by **merging** the approved SHAs (`release-process.md`); PR review | RB-05: remove the copy, rebuild the release from approved SHAs; if a feature carries it, rebuild that feature and re-UAT |
| **Rebase** | Of a feature that had merged `test`: the merge disappears and other teams' commits become new, linear commits. Caught by patch-id: failed-UAT and `test`-only copies (`CHERRY_PICKED_FORBIDDEN_CHANGE`), other teams' copies (`FOREIGN_CHANGE_COPIED`), **even after their branch was deleted**. The owner rebasing their own feature is *not* flagged (tested). Rebase after UAT: new SHAs ≠ approved (`MISSING_APPROVED_FEATURE`, `UNATTRIBUTED_COMMITS`). Rebase-merge of RP into `main`: `UNTRACEABLE_COMMITS` | Merge commits only on shared and release branches; developers never rebase over `test` (RB-02) | RB-04/RB-05: rebuild from the last clean commit (before the test merge), re-run QA and UAT |
| **Cleanup conflict** (a revert of the test merge needed conflict resolution, or was edited) | `REVERTED_WITH_CONFLICT` incident (`paths_not_restored`, `paths_changed_beyond_the_merge`); a release is blocked (`TEST_MERGE_IN_APPROVED` / `CONTAMINATED_APPROVAL`); `RELEASE_BLOCKED` audit event carries the incident and the recovery reference | A revert never counts as a completed cleanup: even a clean `REVERTED` blocks, because the other team's commits stay in the history | RB-04: rebuild from the last clean commit, re-UAT, record `RECOVERY_COMPLETED` via the Governance Record workflow (Task 7) |
| **Manifest missing** (deleted, wrong path, not on the RS/RP branch) | `validate_release.py` / `validate_manifest.py` exit **2** (`Required governance file missing`) or `LOAD:` for an empty or unreadable file; Manifest Validation runs on every push to `RS[0-9]*`/`RP[0-9]*`; the gate cannot pass without it | The manifest is a required file on the release branch; schema-validated; CODEOWNERS (release managers) | RB-06: restore from the release branch history (`git show origin/<RP>~1:release-data/release-manifest.yaml`) via PR |
| **Registry missing** (deleted, corrupt, or replaced) | Exit **2** / `LOAD:`; `INTEGRITY:` when the content differs from the manifest's `uat_registry_sha256` pin; `HISTORY:` when entries vanished compared with the base branch (append-only); missing approver allow-list fails closed (`APPROVERS: ... unusable`) | Registry lives on `main` with CODEOWNERS (UAT leads); the gate requires the pin (`--require-registry-pin`) and reads approvers from the trusted PR base | RB-06 / RB-12: restore from `origin/main` history via PR, re-pin after review |

### Gap found and closed in this analysis

The **rebase** row was evaluated with a real attack, not assumed:
1. A developer merges `test` into `feature/payment`.
2. They run `git rebase main`.
3. UAT approves the result.

Before this task, the release containing another team's `SEARCH` commit was **APPROVED**. The copies have
new SHAs, no merge commit and no shared-branch message, and that team's feature is neither approved nor
rejected for this release.

The new rule 10 in `verify_release_contents.py` now blocks it (`FOREIGN_CHANGE_COPIED`):
- Each merge into a shared branch names the branch it brought in, which makes that branch the owner of
  the commits.
- A release commit is foreign when its patch-id equals a commit owned by a branch that is not approved
  for this release, and the commit itself is not part of the approved content.

### Residual risk (stated honestly)

| Risk | Why | Mitigation |
|---|---|---|
| G1: `test` squashed or merged with an **edited** message, then `test` reset | no commit identity, message or owner remains | content-level check (governance-enhancements §14, open); PR review; UAT on the exact SHA |
| Rule 10 needs the merge into `test` to name its source branch | a hand-edited merge message gives no owner | GitHub's default PR merge messages always name it; the PR check blocks shared-branch merges into features |
| Rule 10 relies on the approved feature's `branch` in the registry | a renamed feature branch looks foreign (false positive, the safe side) | record the branch as merged into `test` |
| `--no-verify` and admin bypass | not visible locally; admins can bypass rulesets | central checks; `enforce_admins`; GHES audit log (M1) |
| Rulesets not yet verified on the client GHES | force-push and merge-method prevention depend on them | sandbox run M1 |

### Evidence

| Failure | Tests |
|---|---|
| Hook missing / disabled / outdated / corrupted | `tests/test_hook_reliability.py` (27), `test_reverse_merge.py::test_scenario2_hook_missing_ci_still_detects`, `test_central_governance.py::test_central_layer_runs_end_to_end_with_hooks_disabled` |
| Fresh clone | `test_release_validator.py::test_scenario_b_fresh_clone_without_local_metadata`, `::test_shallow_clone_is_rejected`, `tests/test_multi_clone.py` |
| Force push | `tests/test_failure_modes.py::test_force_pushed_*`, `::test_approved_commit_lost_to_a_force_push_fails_closed`, `test_client_process.py::test_attack_d_*`, `test_release_integrity.py::test_release_branch_moved_after_certification_is_stale`, `test_uat_validation.py::test_append_only_history_enforced` |
| Squash merge | `test_client_process.py::test_attack_a_*` (edited message: xfail, G1), `::test_squash_merge_into_test_does_not_falsely_block_a_correct_release`, `test_traceability.py` (untraceable) |
| Cherry pick | `test_release_validator.py::test_cherry_picked_rejected_change_is_detected`, `test_client_process.py::test_cherry_picked_test_only_commit_is_still_detected` |
| Rebase | `tests/test_failure_modes.py::test_rebase_*`, `::test_owner_rebasing_their_own_feature_is_not_blocked` |
| Cleanup conflict | `test_reverse_merge.py::test_scenario4_*` |
| Manifest / registry missing | `tests/test_failure_modes.py::test_missing_governance_data_fails_closed_at_the_cli`, `test_manifest_validation.py::test_empty_and_missing_manifest`, `test_uat_validation.py::test_missing_registry_file`, `test_governance_hardening.py::test_missing_or_corrupt_allow_list_fails_closed` |

---

## Error-code reference

Uniform exit codes: `0` pass · `1` validation failed (release blocked) · `2` data/infrastructure error
(blocked) · `3` audit failure (blocked, fail closed). Every non-zero exit fails the required check.

## Failure mode matrix

| Failure | Detection point | Error code(s) | Behaviour | Recovery |
|---|---|---|---|---|
| Missing / broken hooks | `check_hooks.py` (developer safety); CI enforces everything | `HOOK_*`, `HOOKS_*` | No impact on Production | RB-07 |
| Hooks bypassed (`--no-verify`) | Server-side workflows | `TEST_MERGE_DETECTED`, `FORBIDDEN_BRANCH_FLOW` | PR check fails; release proof blocks | RB-02 |
| Invalid manifest (schema) | `validate_manifest.py` | `SCHEMA: <path>: <msg>` | Blocked, exit 1 | Fix via PR |
| Corrupt manifest (YAML syntax, empty, duplicate keys) | loader | `LOAD:`, `duplicate key` | Blocked, exit 2 | RB-06 |
| Unquoted version (`2.3` → float) | schema | `SCHEMA: .../version` | Blocked | Quote values |
| Invalid / corrupt registry | `validate_uat_registry.py` | `SCHEMA:`, `LOAD:` | Blocked | RB-06 |
| Registry history rewritten | append-only check | `HISTORY:` | Blocked | Restore entry, append new |
| Self-approval | SoD | `SEGREGATION:` | Blocked | Different approver |
| Failed UAT included | cross-validation | `FAILED_UAT` | Blocked | Remove from manifest |
| Missing UAT | cross-validation | `MISSING_UAT` | Blocked | Complete UAT |
| Unknown feature | cross-validation / proof | `UNKNOWN_FEATURE`, `UNATTRIBUTED_COMMITS` | Blocked | Register or remove |
| Expired / revoked approval | cross-validation | `EXPIRED_UAT`, `FAILED_UAT` | Blocked | Re-UAT |
| Rejected feature content in release | proof | `REJECTED_CONTENT_INCLUDED` | Blocked | RB-03 |
| Foreign test commits | proof | `TEST_ARTIFACTS_INCLUDED`, `TEST_ONLY_COMMITS` | Blocked | RB-03 |
| Approved SHA itself contaminated | proof | `CONTAMINATED_APPROVAL`, `TEST_MERGE_IN_APPROVED` | Blocked | RB-04 |
| Cherry-picked rejected change | patch-id | `CHERRY_PICKED_FORBIDDEN_CHANGE` | Blocked | RB-05 |
| Copy (rebase / cherry-pick) of another team's commit from `test` | patch-id + owner of the merge into test | `FOREIGN_CHANGE_COPIED` | Blocked | RB-05 |
| Approved feature missing from release | proof | `MISSING_APPROVED_FEATURE` | Blocked | Merge approved SHA |
| Conflicting data (manifest vs registry SHA/branch, approved+rejected, same-time PASSED/FAILED, one version → two SHAs) | validators | `CONFLICT:` | Blocked; ambiguous registry decisions resolve to most restrictive status | RB-06 |
| Registry pin mismatch | `uat_registry_sha256` | `INTEGRITY:` | Blocked | Re-pin after review |
| Manual/evil merge resolution | proof | `MANUAL_MERGE_RESOLUTION` | Warning (error if `strict_merges`) | Resolve in feature branch |
| Shallow clone / missing refs | `GitRepo` | `REPOSITORY:`, `REF:` | Blocked (fail closed) | RB-10 |
| Git not available / repo not found | engine | `GIT:` | Blocked, exit 2 | Fix runner |
| Audit write failure | `AuditLogger(required=True)` | `AUDIT FAILURE` | Blocked, exit 3 | RB-08 |
| Audit tampering | `verify_chain` | `AUDIT INTEGRITY` | `integrity_ok: false`, exit 3 | RB-08 |
| Partial execution (job killed, runner lost) | `audit-publish`, `--require-events`, atomic report writes | `AUDIT_GAP` | Gate never reported success → merge/deploy impossible | Re-run workflow |
| Traceability gap | `build_traceability.py` | `TRACEABILITY:` | Blocked | Add PR/approval/deployment link |
| GitHub API unavailable | traceability (online) | `GitHub API lookup failed` | Blocked (fail closed) | Re-run; offline mode is for local use only |
| Pending-UAT feature in the release | proof | `REJECTED_CONTENT_INCLUDED` (feature named, `UAT_PENDING`) | Blocked | Remove it; release after PASSED |
| Approved but unselected feature in the release | proof | `UNATTRIBUTED_COMMITS` | Blocked | Add to manifest (with pin) or remove |
| Approver not allow-listed / not authorised / inactive | registry, release | `APPROVER:` | Blocked | RB-13 |
| Back-dated UAT decision | append-only check | `HISTORY: ... back-dated` | Blocked | Re-record with current time |
| Registry not pinned / changed after pin | release | `INTEGRITY:` | Blocked | RB-12 |
| Approval expired or revoked after the gate | pre-deploy re-verification | `FAILED_UAT`, `EXPIRED_UAT` | Deployment blocked | Re-UAT, new gate run |
| Deployed tree is not the gated SHA | deploy job | `checked out X, gate approved Y` | Deployment blocked | Re-run from the gate |
| Feature deployed to Test without a record | reconciliation | `MISSING_RECORD` | Not selectable | RB-11 |
| Incomplete / orphan / rewritten / untested / contaminated record | reconciliation | `INCOMPLETE_RECORD`, `ORPHAN_RECORD`, `REWRITTEN_HISTORY`, `UNTESTED_APPROVAL`, `CONTAMINATED_APPROVAL` | Not selectable | RB-11 |
| Repeated run | all scripts | - | Identical verdict and proof digests; audit chain continues (tested, A7) | none needed |
| Interrupted audit write (truncated last line) | `AuditLogger` resume | `AUDIT FAILURE` | Next mandatory run blocked (exit 3) | RB-08: archive the file, start a new one |

## Partial execution guarantees
- Required status checks report success only when a job *completes* successfully. A cancelled, timed-out or
  crashed job leaves the check failed/pending, so a merge cannot happen.
- `production-gate` uses `cancel-in-progress: false`; the deploy job `needs: gate`.
- Reports are written atomically (`tmp` + `os.replace`); audit events are `fsync`ed line by line, so a crash
  leaves at worst a truncated final line, which `create_audit_report.py` reports as a possible partial write.

## Conflict resolution rules
1. Most restrictive wins on equal timestamps (`REVOKED` > `FAILED` > `PENDING` > `PASSED`).
2. The latest decision per `(feature, version)` is effective; a later `REVOKED` beats an earlier `PASSED`.
3. A version maps to exactly one SHA and one branch; otherwise `CONFLICT`.
4. Manifest SHAs, if given, must equal the registry SHA; the registry is authoritative.
5. A feature whose latest registry status is `FAILED`/`REVOKED` is forbidden even if omitted from
   `rejected_features` (`AUTO_REJECTED`).
