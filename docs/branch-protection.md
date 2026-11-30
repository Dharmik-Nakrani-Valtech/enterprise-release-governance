# Branch Protection - Recommended Settings

Branch protection is what turns the workflows from "reports" into **controls**: without required status
checks a failing workflow does not stop a merge. Prefer **repository rulesets** (they also apply to admins
when bypass lists are empty); classic branch protection payloads are given for older GHES versions.
Verify each setting is available on your GHES version.

## Summary

| Setting | `main` | `stage` | `test` | `release/*` | `feature/*` |
|---|---|---|---|---|---|
| Require pull request | ✅ | ✅ | ✅ | - (push restricted to release managers) | optional |
| Required approvals | **2** | **1** | 1 | - | - |
| Dismiss stale approvals on new commits | ✅ | ✅ | ✅ | - | - |
| Require review from CODEOWNERS | ✅ | ✅ | - | - | - |
| Require approval of most recent push | ✅ | ✅ | - | - | - |
| Required status checks | all (below) | release + PR checks | PR Validation | runs on push; enforced at the PR into `stage`/`main` | - (see below) |
| Require branches up to date | ✅ | ✅ | - | - | - |
| Block direct push | ✅ | ✅ | ✅ | everyone except `release-managers` | - |
| Block force push | ✅ | ✅ | ✅ | ✅ | ✅ (shared branches) |
| Block deletion | ✅ | ✅ | ✅ | ✅ | - |
| Allowed merge methods | **merge commit** | merge commit | merge commit | merge commit | any |
| Require signed commits | recommended | recommended | - | recommended | - |
| Include administrators / empty bypass list | ✅ | ✅ | ✅ | ✅ | - |

Why "merge commit only": squash and rebase create new SHAs, which breaks the binding between a UAT approval
and the commits that reach Production. The release proof would (correctly) report them as unattributed.

### Required status checks

| Branch | Checks |
|---|---|
| `main` | `PR Validation / branch-policy`, `PR Validation / test-merge-detection`, `PR Validation / governance-data`, `PR Validation / unit-tests`, `Release Validation / validate-release`, `Production Gate / gate` |
| `stage` | `PR Validation / branch-policy`, `PR Validation / test-merge-detection`, `PR Validation / governance-data`, `Release Validation / validate-release` |
| `test` | `PR Validation / branch-policy`, `PR Validation / test-merge-detection`, `PR Validation / governance-data` |
| `feature/*` | none required. Requiring checks on `feature/*` would also reject ordinary developer pushes. A `test -> feature/*` PR still shows failing `branch-policy` / `test-merge-detection` checks, and a contaminated feature can never reach `stage`/`main` because the release proof rejects it. |

Path-filtered workflows (`Manifest Validation`, `UAT Validation`) should **not** be required globally (a
skipped required check blocks merges); their logic is also executed by `PR Validation / governance-data`.

## Ruleset example (`main`) - REST

```bash
# Requires a token with admin:repo / repository administration permission.
# Review the payload, then apply. Export the current rulesets first for rollback:
gh api repos/$OWNER/$REPO/rulesets > rulesets-backup-$(date +%Y%m%d).json

gh api -X POST repos/$OWNER/$REPO/rulesets --input - <<'JSON'
{
  "name": "protect-main",
  "target": "branch",
  "enforcement": "active",
  "bypass_actors": [],
  "conditions": { "ref_name": { "include": ["refs/heads/main"], "exclude": [] } },
  "rules": [
    { "type": "deletion" },
    { "type": "non_fast_forward" },
    { "type": "required_signatures" },
    { "type": "pull_request", "parameters": {
        "required_approving_review_count": 2,
        "dismiss_stale_reviews_on_push": true,
        "require_code_owner_review": true,
        "require_last_push_approval": true,
        "required_review_thread_resolution": true,
        "allowed_merge_methods": ["merge"] } },
    { "type": "required_status_checks", "parameters": {
        "strict_required_status_checks_policy": true,
        "required_status_checks": [
          { "context": "branch-policy" }, { "context": "test-merge-detection" },
          { "context": "governance-data" }, { "context": "unit-tests" },
          { "context": "validate-release" }, { "context": "gate" } ] } }
  ]
}
JSON
```

Repeat for `stage` (`required_approving_review_count: 1`) and `test` (1 approval, PR checks only).
For `release/**` use `deletion` + `non_fast_forward` plus a push restriction (ruleset `update` rule with the
`release-managers` team as the only bypass actor): release managers assemble release branches by pushing
`--no-ff` merges of approved SHAs, `Release Validation` runs on every push, and the PR into `stage`/`main`
cannot merge until it passes. For `feature/**` create a ruleset with
`non_fast_forward` (no force push) only. Optionally add a `pull_request` rule with 0 approvals if your teams
work exclusively through PRs into feature branches; then the PR Validation checks can be required there too.

> Status-check contexts are the **job names** as reported by GitHub. Confirm the exact strings on a test PR
> (Settings → Rules → "Add checks" offers recently reported contexts).

## Classic branch protection (older GHES) - `main`

```bash
gh api -X PUT repos/$OWNER/$REPO/branches/main/protection --input - <<'JSON'
{
  "required_status_checks": { "strict": true,
    "contexts": ["branch-policy","test-merge-detection","governance-data","unit-tests","validate-release","gate"] },
  "enforce_admins": true,
  "required_pull_request_reviews": { "required_approving_review_count": 2,
    "dismiss_stale_reviews": true, "require_code_owner_reviews": true, "require_last_push_approval": true },
  "restrictions": null,
  "required_linear_history": false,
  "allow_force_pushes": false,
  "allow_deletions": false,
  "required_conversation_resolution": true
}
JSON
```

`required_linear_history` must stay **false**: linear history forbids the merge commits the proof relies on.

## Repository settings

- Settings → General → Pull Requests: allow **merge commits**; disable squash and rebase merging if rulesets
  with `allowed_merge_methods` are not available on your version.
- Settings → Environments → `production`: required reviewers (release approvers group), prevent self-review,
  deployment branches = `main` only, wait timer optional.
- Settings → Actions → General: workflow permissions "Read repository contents"; disable "Allow GitHub
  Actions to create and approve pull requests".
- CODEOWNERS (`.github/CODEOWNERS`) with real team slugs.

## Rollback

Restore exported rulesets (`gh api -X PUT repos/$OWNER/$REPO/rulesets/<id> --input backup.json`) or reapply the
previous classic protection JSON. Never "temporarily disable" protection to ship a release; use the
emergency procedure in [operations-runbook.md](operations-runbook.md) (RB-09).
