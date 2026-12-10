# Traceability Model

> Every production change must be traceable:
> **Production Commit → Release → Feature → PR → UAT Approval → Approver**

Implementation: [scripts/build_traceability.py](../scripts/build_traceability.py). Tests:
[tests/test_traceability.py](../tests/test_traceability.py) (acceptance A16).

## 1. Model

| Link | Source of truth | Check | Missing link (blocks) |
|---|---|---|---|
| Production commit | git: `rev-list(production) − base` | resolves; base is the production state **before** this release | `PRODUCTION_COMMIT`, `BASE` |
| → Release | manifest `release_id`, `release_branch`, `change_ticket`, `created_by` | release tip is contained in the production commit | `RELEASE` |
| → Feature | UAT registry: latest decision for the manifest's feature and version, with its `commit_sha` | the commit is reachable from the approved SHA, and the approved SHA is in production | `UNTRACEABLE_COMMITS`, `feature_in_production_commit` |
| → PR | manifest and registry `pull_requests`; online: GitHub API `commits/{sha}/pulls` | at least one PR; online: merged and containing the approved SHA | `pull_request`, `merged_pull_request_containing_approved_commit` |
| → UAT approval | registry entry: `entry_id`, `status`, `timestamp`, `evidence` | status `PASSED`; the manifest `approval.uat_entry_id` names this entry | `passed_uat_approval`, `uat_approval_matching_manifest` |
| → Approver | registry `approver`, checked against `uat-approvers.json` | present; authorised for the feature (allow-list) | `approver`, `authorised_approver` |
| (→ Deployment) | deploy job: run id, environment, actor, URL | present after deployment | `deployment` |

### Commit classes

Every commit the release adds to production gets one of these classes:

| Class | Meaning | Traced to |
|---|---|---|
| `FEATURE` | reachable from the UAT-approved SHA of an approved feature | release, feature(s), PRs, UAT entry, approver |
| `RELEASE_MERGE` | merge commit that assembles the release or merges it into main; every parent is traced or on base | release |
| `GOVERNANCE` | non-merge commit changing only the manifest, registry or approvers | release (the data is validated separately) |
| `UNTRACEABLE` | anything else: a direct commit, test content, rejected or post-approval work | **nothing: the gate blocks** |

A `RELEASE_MERGE` carries no traceability of its own; it only joins traced commits. Task 5's strict-merge
rule (`MANUAL_MERGE_RESOLUTION`) makes sure such a merge adds no content of its own.

## 2. Pseudo logic

```text
base   = --base-ref | first parent of production (when it merges the release) | manifest base branch
for f in manifest.approved_features:
    e = latest registry entry (f, version)
    chain[f] = release, feature(e.commit_sha in production), PRs, UAT(e PASSED, matches manifest approval),
               approver(e.approver authorised for f), deployment
    missing[f] = links that are absent or inconsistent
for c in rev_list(production) - base:
    F = {f : c reachable from e(f).commit_sha}
    class = FEATURE(F)              if F
          | RELEASE_MERGE           if merge and every parent traced or on base
          | GOVERNANCE              if only governance files changed
          | UNTRACEABLE             otherwise                         -> error UNTRACEABLE_COMMITS
    complete(c) = all chain[f] complete for f in F
valid = no errors, every chain complete, no UNTRACEABLE commit
```

## 3. Reports

`--report-dir DIR` writes three files, also uploaded with the audit artifact (400-day retention):

| File | Audience | Content |
|---|---|---|
| `traceability.json` | systems, auditors | full report: feature chains, per-commit chains, summary, errors |
| `traceability.md` | release manager, CAB, auditor | status, commit counts per class, feature-chain table, production-commit table, errors |
| `traceability-commits.csv` | audit spreadsheet | one row per commit and feature: production commit, commit, subject, author, class, release, change ticket, feature, version, PRs, UAT entry, status, approved at, approver, authorised, complete |

Commit subjects are user-controlled. Before they go into a report:
- in the CSV, a leading `= + - @` is prefixed with `'`, so a spreadsheet does not run it as a formula;
- in the Markdown, `|` is escaped, so a subject cannot break the table.

The reports name the commit author, not the author's email (data minimisation).

Where it runs:
- **Gate (pre-deployment):** `--base-ref` is the PR base and the deployment link is pending. Reports go
  to `audit/out/traceability/`.
- **Deploy (post-deployment):** `--base-ref` is the gate's base, and the deployment record is
  required. Reports go to `audit/out/traceability-production/`.
- **Single commit:** to answer "where did this production commit come from?":

  ```bash
  python scripts/build_traceability.py --repo . --production-ref origin/main --base-ref <main before release> \
      --approvers release-data/uat-approvers.json --commit <sha>
  ```

  It exits 0 when the chain is complete. It exits 1 when the commit is untraceable or not part of that
  release.

## 4. Limits

- Offline, the PR link is *declared*: the numbers come from the manifest or registry and are marked
  `verification: offline`. In GitHub Actions, `GITHUB_REPOSITORY` and `GITHUB_TOKEN` are set, so the
  check runs online and verifies the PR. Online mode has not been run on the client GHES yet (M1).
- Approver identity is the registry's directory id, checked against the allow-list. It is not
  authenticated against the identity provider (open item, [final-proposal.md §9](final-proposal.md#9-limitations-and-open-decisions)).
- Commit `author` is taken from git config, not from GitHub authentication.
- The release must reach `main` as a merge commit. A squash or rebase merge of RP into main creates
  new commits with no feature lineage, so they show as `UNTRACEABLE` and the run fails (the safe
  side). The `main` ruleset already allows merge commits only (`branch-protection.md`, allowed merge methods).
- Traceability shows where each commit came from. Whether the release content is correct is decided
  by Task 5 (`verify_release_contents.py`), which the gate runs first.
