# GitHub Actions Workflows

All workflows run on a fresh runner, check out with `persist-credentials: false`, install pinned Python
dependencies and write hash-chained audit events to `audit/out/*.jsonl`, uploaded as `audit-*` artifacts.

| Workflow | Trigger | Validates | Required check name |
|---|---|---|---|
| `pr-validation.yml` | every PR | branch rules, test-merge detection in PR commits, manifest, registry (append-only + SoD), unit tests | `PR Validation / branch-policy`, `/ test-merge-detection`, `/ governance-data`, `/ unit-tests` |
| `manifest-validation.yml` | PR/push touching manifest/schema | manifest schema + semantics, cross-check with registry | `Manifest Validation / validate-manifest` |
| `uat-validation.yml` | PR/push touching registry/schema | registry schema, conflicts, append-only history, SoD | `UAT Validation / validate-registry` |
| `release-validation.yml` | push `RS[0-9]*`/`RP[0-9]*`, PR into `stage`/`main` (target derived: RS → stage, RP → production) | release content proof, UAT approval, manifest integrity, release-branch name | `Release Validation / validate-release` |
| `production-gate.yml` | PR into `main`, push to `main`, manual | branch source, full release validation, traceability; then deploy via `production` environment | `Production Gate / gate` |
| `audit-publish.yml` | completion of any of the above | consolidates artifacts, verifies hash chains, publishes 400-day artifact; flags runs that produced no events | - |

## pr-validation

1. **branch-policy** - `detect_test_merge.py --check-branches`. Blocks e.g. `test -> feature/payment`,
   `feature/* -> main`, `feature/reporting -> feature/payment`.
2. **test-merge-detection** - scans `base.sha..head.sha` for merges whose parent is on `test`'s first-parent
   chain, `test`-only merge commits, direct `test` commits, and "Merge branch 'test'" subjects.
3. **governance-data** - validates both data files; registry compared against the PR base revision for
   append-only history; the PR author may not self-approve. Manifest/registry cross-validation blocks for PRs
   touching `release-data/` or targeting `stage`/`main`.
4. **unit-tests** - full pytest suite, including real-git scenario tests.

## release-validation

Runs `validate_release.py --verify-git --base-ref origin/main --release-ref <sha>
--expected-release-branch <branch>`. The head branch must equal `release_branch` in the manifest.

## production-gate

```
gate (PR + push + dispatch)                     tooling from .governance-tools/ (PR base / main)
  ├─ branch source must be RP[0-9]*                (PR only)
  ├─ registry append-only + approvers           (vs. the registry at the base of the range)
  ├─ validate_release --verify-git              (range: PR base..head, or push before..after)
  │    --require-registry-pin --approvers
  ├─ build_traceability --pre-deployment        (PR links verified online via GITHUB_TOKEN)
  └─ PRODUCTION_GATE audit decision + report
deploy (push/dispatch only, needs gate, environment: production)
  ├─ checked-out SHA == gated SHA, and on main
  ├─ re-validate against the CURRENT registry on main (expired / revoked since the gate?)
  ├─ deploy/deploy.sh <exact SHA>               (organisation integration point, see deploy/README.md)
  ├─ build_traceability with deployment record  (complete chain or fail)
  └─ PRODUCTION_DEPLOYMENT audit event
```

**Trusted tooling.** On pull requests the gate runs `scripts/`, `schemas/` and `requirements.txt` from the
PR's base commit, so a PR cannot change the rules it is judged by. A change to the validators therefore
takes effect only after it has been merged through its own reviewed PR.

On push to `main`, the verified range is `before..after`. The release PR's merge commit is an assembly merge
(parents: previous `main` and the release tip), so the proof still holds.

## audit-publish

Triggered by `workflow_run` and checks out the **default branch** (trusted code). Downloads `audit-*`
artifacts of the triggering run. If none exist it records an `AUDIT_GAP` event and fails - a partial
execution becomes visible rather than silent.

## Hardening checklist for workflows

- Replace `@v4`/`@v5` tags with full commit SHAs (Dependabot can keep them updated).
- On GHES, confirm `actions/upload-artifact@v4` / `download-artifact@v4` support for your version; use the
  version your instance supports.
- Configure `production` environment: required reviewers, "prevent self-review", deployment branches = `main`.
- Restrict "Allow GitHub Actions to create and approve pull requests" = off.
