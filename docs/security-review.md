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

## 2. Dangerous operations - identified and replaced

| Dangerous operation | Why it is dangerous | Safe alternative used here | Why the alternative is safe |
|---|---|---|---|
| `git reset --hard <ref>` | Silently discards uncommitted work and moves the branch; on shared branches followed by a force-push it destroys others' history and audit evidence | `git reset --keep ORIG_HEAD` (local, unpushed only) after `git branch backup/...` | `--keep` aborts if any local change would be lost; the backup ref preserves the old tip |
| `git reset --hard` to "clean" a pushed branch | Requires a force-push; rewrites shared history; breaks UAT ↔ SHA binding | Rebuild a new branch from the approved SHA: `git switch -c <branch>-v2 <sha>` + `git cherry-pick` | History is additive; old branch remains as evidence |
| `git clean -fd` | Permanently deletes untracked files (local configs, evidence, uncommitted work) with no undo | `git clean -nd` (dry run) → `git clean -id` (interactive) or `git stash push --include-untracked` | Dry run shows impact; stash is recoverable (`git stash list/pop`) |
| `git push --force` | Overwrites remote history, can delete colleagues' commits, invalidates approvals | Never on shared branches (blocked by `non_fast_forward`). For a private, unshared branch only: `git push --force-with-lease=<branch>:<expected-sha> --force-if-includes` | Lease refuses if the remote moved since you last fetched; `--force-if-includes` ensures you integrated remote changes |
| `git revert -m 1 <merge>` as contamination cleanup | Not destructive, but leaves foreign commits in ancestry; a later re-merge silently *drops* their content ("revert of revert" trap) | Rebuild from approved SHA (RB-02) | Ancestry and content both clean, proof holds |
| `git checkout -- .` / `git restore .` blindly | Discards local modifications | `git restore --source=<ref> -- <specific path>` after `git diff` | Scoped and reviewable |
| Squash / rebase merges into `test`, `RS-*`, `RP-*`, `stage`, `main` | New SHAs break the approval binding | Merge commits only (ruleset `allowed_merge_methods`) | Commit identity preserved |

The governance scripts themselves cannot perform any of these: `GitRepo._run` rejects every sub-command outside
`{rev-parse, rev-list, merge-base, cat-file, log, for-each-ref, patch-id, diff-tree, symbolic-ref}` (unit-tested).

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
