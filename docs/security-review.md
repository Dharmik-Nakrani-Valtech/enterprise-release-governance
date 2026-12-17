# Security Review

## 1. Threat model

| # | Threat | Actor | Control | Residual risk |
|---|---|---|---|---|
| T1 | Unapproved feature reaches Production via `test -> feature/*` | Developer (accidental) | Release proof (C-06), detection (C-02), branch policy (C-01) | Low |
| T2 | Hooks bypassed (`--no-verify`), deleted, never installed | Developer | Hooks are advisory; all gates are server-side required checks | None for release integrity |
| T3 | Merge through the GitHub UI | Anyone with write | Required status checks + rulesets apply to UI merges | Low |
| T4 | Admin override of protection | Repo admin | Rulesets with empty bypass list, `enforce_admins`, audit log review | Medium - organisational |
| T5 | Forged / self-granted UAT approval | Developer | CODEOWNERS `uat-leads`, SoD check `--submitter`, append-only history, approver allow-list per feature (owned by Security) | Low; an allow-listed lead could still name another listed lead - see governance-enhancements.md §10 |
| T6 | Rewriting past approvals | Insider | Append-only check vs. base branch, git history, audit chain | Low |
| T7 | Release manager approving own feature | Release manager | SoD: `created_by` ≠ approver | Low |
| T8 | Cherry-pick of rejected code under a new SHA | Developer | Patch-id fingerprint (C-07) | Medium for hand-retyped changes (caught only if outside an approved SHA) |
| T9 | Workflow script injection via branch names / PR titles | External contributor | Untrusted values passed via `env:`; no `${{ }}` in `run:` | Low |
| T10 | Privileged workflow running PR code | External contributor | No `pull_request_target`; `audit-publish` (`workflow_run`) checks out the default branch only | Low |
| T11 | Token leakage | Any | `persist-credentials: false`, least-privilege `permissions:`, token never logged | Low |
| T12 | Tampering with audit evidence | Insider | SHA-256 hash chain, report digest, 400-day artifacts, SIEM export. A fully recomputed chain verifies (reproduced in review): integrity depends on the artifact store and SIEM copy, not on the chain alone | Medium until the chain head is anchored outside the repository (signed or sent to SIEM at write time) |
| T13 | Supply-chain compromise of actions/deps | Third party | Pin actions to SHAs, pinned `requirements.txt`, Dependabot | Medium until SHA pinning is applied |
| T14 | Destructive tooling | Tool bug | `GitRepo` allow-list of read-only commands | None |
| T15 | PR weakens the validator, schema or dependency that judges it | Developer / insider | Gating workflows run tooling checked out from the PR **base** (`.governance-tools/`); CODEOWNERS on `scripts/`, `schemas/`, `tests/`, `requirements.txt` | Low |
| T16 | Approval expires or is revoked between gate and deployment (time-of-check / time-of-use) | Process | Deploy job re-validates against the current registry on `main` and asserts deployed SHA == gated SHA | Low |
| T17 | Back-dated decision overrides a revocation | Insider | Back-dating within a feature is an error | Low |
| T18 | Registry changed after the release was approved | Insider | Mandatory `uat_registry_sha256` pin for production | Low |
| T19 | Local metadata tampering: replace refs / grafts hide a test merge, redirected `GIT_*` environment, faked `origin/*` refs, redirected `origin`, edited local governance data or audit files | Developer / release manager (local clone) | Tools ignore replace refs, grafts and redirecting env (`--no-replace-objects`, scrubbed env); CI uses fresh clones; `check_clone_state.py` reports overrides, stale or faked refs, unexpected origin, local-only data | Low for Production (CI is authoritative); local verdicts are trustworthy only with a CONSISTENT clone check |

## 2. Dangerous operations - identified and replaced

| Dangerous operation | Why it is dangerous | Safe alternative used here | Why the alternative is safe |
|---|---|---|---|
| `git reset --hard <ref>` | Silently discards uncommitted work and moves the branch; on shared branches followed by a force-push it destroys others' history and audit evidence | `git branch backup/...` then `git reset --keep <merge-sha>^1` (local, unpushed only), with the merge SHA the hook or PR check printed | `--keep` aborts if any local change would be lost; the backup ref preserves the old tip; an explicit SHA cannot point at the wrong commit |
| `git reset --hard` to "clean" a pushed branch | Requires a force-push; rewrites shared history; breaks UAT ↔ SHA binding | Rebuild a new branch from the approved SHA: `git switch -c <branch>-v2 <sha>` + `git cherry-pick` | History is additive; old branch remains as evidence |
| `git clean -fd` | Permanently deletes untracked files (local configs, evidence, uncommitted work) with no undo | `git clean -nd` (dry run) → `git clean -id` (interactive) or `git stash push --include-untracked` | Dry run shows impact; stash is recoverable (`git stash list/pop`) |
| `git push --force` | Overwrites remote history, can delete colleagues' commits, invalidates approvals | Never on shared branches (blocked by `non_fast_forward`). For a private, unshared branch only: `git push --force-with-lease=<branch>:<expected-sha> --force-if-includes` | Lease refuses if the remote moved since you last fetched; `--force-if-includes` ensures you integrated remote changes |
| `git revert -m 1 <merge>` as contamination cleanup | Not destructive, but leaves foreign commits in ancestry; a later re-merge silently *drops* their content ("revert of revert" trap) | Rebuild from approved SHA (RB-02) | Ancestry and content both clean, proof holds |
| `git checkout -- .` / `git restore .` blindly | Discards local modifications | `git diff` → `git stash push -m ... -- <path>` → `git restore --source=<ref> -- <path>` | Scoped, reviewable and recoverable (`git stash list`) |
| `git reset --keep ORIG_HEAD` (previous advice) | Not destructive, but `ORIG_HEAD` moves with every pull, rebase or reset: the reset can silently target the wrong commit | `git reset --keep <merge-sha>^1` after `git log -1 <merge-sha>` | The exact commit is named and checked first |
| Branch deletion (`git branch -D`) of a local branch with a shared name | Loses unpushed commits | `git branch -m <name> wip/<name>` | Nothing is lost; the name no longer looks central |
| Squash / rebase merges into `test`, `RS[0-9]*`, `RP[0-9]*`, `stage`, `main` | New SHAs break the approval binding | Merge commits only (ruleset `allowed_merge_methods`) | Commit identity preserved |

The governance scripts themselves cannot perform any of these: `GitRepo._run` rejects every sub-command outside
`{rev-parse, rev-list, merge-base, cat-file, log, for-each-ref, patch-id, diff-tree, symbolic-ref, ls-remote}`, and
`git config` except its reading forms (unit-tested, including `replace`, `update-ref`, `gc`, `reflog expire`).

## 3. Workflow hardening review

| Check | Status |
|---|---|
| Top-level `permissions: contents: read` | ✅ all workflows |
| Elevated permissions scoped per job (`pull-requests: read`, `deployments: write`, `actions: read`) | ✅ |
| `persist-credentials: false` on checkout | ✅ |
| No `pull_request_target` | ✅ |
| Untrusted inputs via `env:` only | ✅ |
| Gating workflows execute trusted (base-commit) tooling, not PR code | ✅ `production-gate`, `release-validation` |
| `workflow_run` workflow runs trusted default-branch code, treats artifacts as data | ✅ |
| Production deploy behind protected environment | ✅ (configure reviewers) |
| Concurrency: production gate never cancelled mid-decision | ✅ `cancel-in-progress: false` |
| Actions pinned to commit SHAs | ⚠️ tags used for readability - pin before go-live |

## 4. Data protection
- Registry stores approver IDs and optional work emails only; use directory IDs, not personal data beyond need.
- Evidence is referenced by URI + SHA-256, not embedded; evidence stores keep their own access control.
- Never put credentials, tokens or connection strings into manifest, registry, evidence URIs or audit `details`.
  `GITHUB_TOKEN` is read from the environment and never written to output.

## 5. Residual risks and owners
| Risk | Mitigation owner | Action |
|---|---|---|
| Admin bypass (T4) | Security Engineering | Empty bypass lists; review the enterprise audit log for ruleset changes monthly |
| Hand-retyped rejected code (T8) | Code reviewers | CODEOWNERS on feature areas; reviewers check release PR diff |
| Action supply chain (T13) | Platform Engineering | SHA-pin actions, enable Dependabot for `github-actions` and `pip` |
| GHES feature gaps | Platform Engineering | Confirm ruleset merge-method restriction and artifact v4 support on your GHES version |

This review documents design intent; it is not a substitute for Valtech's or the client's formal security
approval process.

## 5. Task 9 - Unsafe commands and local metadata tampering

### 5.1 Inventory: every unsafe command in the repository

The repository was scanned for each unsafe pattern (`tests/test_security_hardening.py::test_no_unsafe_command_is_recommended`
keeps it that way):

| Command | Found in | Risk | Replacement (now in place) |
|---|---|---|---|
| `git reset --hard` | nowhere as advice; only in §2 and `architecture.md`, which name it to forbid it, and in test fixtures that build throw-away sandboxes | data loss, history rewrite | `git branch backup/<b>-<date>` + `git reset --keep <merge-sha>^1` |
| `git clean -fd` | nowhere as advice | permanent loss of untracked files | `git clean -nd` → `git clean -id`, or `git stash push --include-untracked` |
| Force push | nowhere as advice; RB-02/03/04 say "do not force-push" | overwrites shared history, invalidates approvals | shared branches: never (rulesets `non_fast_forward`); private branch: `--force-with-lease=<b>:<sha> --force-if-includes`; a **force-pushed shared branch is restored without another force push**: push the good SHA to `restore/<b>-<date>`, then an admin restores through a reviewed, time-boxed bypass recorded with the Governance Record workflow |
| `git reset --keep ORIG_HEAD` | hooks, detector, runbook RB-02, recovery map | **wrong target**: `ORIG_HEAD` moves with every pull, rebase or reset | **replaced**: exact `<merge-sha>^1`; post-merge prints the real SHA |
| `git restore --source … -- <path>` with no copy | runbook RB-06, RB-07, clone check remedy | local edits lost | **replaced**: `git stash push -m … -- <path>` first (recoverable) |
| `git checkout -- .githooks/` | Task 8 failure table | local edits lost | **replaced**: diff, stash, restore |
| `git branch -D` | none (clone check suggests `git branch -m <b> wip/<b>`) | unpushed commits lost | rename instead |
| `git push --no-verify` | `demo/setup_demo.py` only (seeds a throw-away bare repository with the accident) | skips the developer safety net | commented as sandbox-only; real enforcement is server-side |
| `git rebase` over `test`, squash merges into shared or release branches | process | foreign code without identity; broken SHA binding | merge commits only (rulesets); rule 10 `FOREIGN_CHANGE_COPIED` (Task 8) |

### 5.2 Local metadata tampering

| Tampering | Effect before | Now |
|---|---|---|
| `git replace <test-merge> <fake>` or a `.git/info/grafts` line | **Reproduced:** `git log` and the tools saw a plain commit; in a release manager's clone the four contamination findings (`TEST_MERGE_IN_APPROVED`, `CONTAMINATED_APPROVAL`, `REJECTED_CONTENT_INCLUDED`, `TEST_ARTIFACTS_INCLUDED`) disappeared | `GitRepo` runs `git --no-replace-objects` with `GIT_NO_REPLACE_OBJECTS=1` and `GIT_GRAFT_FILE=/dev/null`: same verdict as an untampered clone (tested). The clone check reports `LOCAL_HISTORY_OVERRIDE` |
| `GIT_DIR`, `GIT_OBJECT_DIRECTORY`, `GIT_REPLACE_REF_BASE`, `GIT_CONFIG_PARAMETERS`, … set in the shell | tools could read another repository or objects | scrubbed before every git call (tested) |
| `core.fsmonitor` set in `.git/config` | a configured program could run on git calls | `-c core.fsmonitor=false` |
| `refs/remotes/origin/*` moved with `update-ref` | local verdict on fake "central" state | the clone check compares with `git ls-remote origin` (`STALE_REF`); CI uses fresh clones |
| `remote.origin.url` pointed to a fork | the clone check compared with the wrong server | `--expected-origin` / `RELEASE_GOVERNANCE_ORIGIN` → `ORIGIN_UNEXPECTED`; URLs are printed with credentials masked |
| `objects/info/alternates` | objects borrowed from another repository | `ALTERNATE_OBJECTS` warning |
| `.git/shallow` edited | truncated history | fail closed (`REPOSITORY: shallow clone`, `CLONE_SHALLOW`) |
| Hook files or `core.hooksPath` edited | developer safety net off | `check_hooks.py` (checksum vs lock from `origin/main`); never affects Production |
| Local manifest / registry / approvers edited | local verdict on local decisions | `LOCAL_GOVERNANCE_DATA`; CI reads the server's data, approvers from the trusted PR base |
| Local audit files edited or re-chained | — | local files are not evidence (`--append` refused outside CI); CI artifacts are. A fully re-computed chain still verifies (T12, open: anchor the chain head outside the repository) |

### 5.3 Remaining risks

- T12: anchoring the audit chain head (signing or SIEM at write time). Artifact attestations depend on GHES
  support (M1).
- T13: actions are not pinned to SHAs and there is no hashed requirements lock.
- Admin bypass of rulesets is organisational (T4).

