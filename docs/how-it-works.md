# How Release Governance Works

A short overview for everyone involved in releases. Technical detail is in
[final-proposal.md](final-proposal.md) and the other documents in this folder.

## The problem it solves

All teams share the `test` branch for QA. If a developer accidentally merges `test` into their feature branch,
that branch now also contains other teams' unapproved work, features that failed UAT and temporary test code.
Without a check, all of it could reach Production under the approval of one feature.

**This toolkit makes sure that only code that passed UAT reaches Production, even after such a mistake.**

## The release process (unchanged)

```mermaid
flowchart LR
    M[main] --> F[feature/*]
    F -->|QA| T[test]
    F -->|selected features| RS[RS-YYYY-MM-DD]
    RS -->|UAT| S[stage]
    F -->|UAT-approved features| RP[RP-YYYY-MM-DD]
    RP -->|Production| M
```

| Step | Branch | What happens |
|---|---|---|
| Develop | `main` → `feature/*` | A developer builds a feature |
| QA | `feature/*` → `test` | The feature is tested together with other teams' work |
| UAT | `main` + selected features → `RS-YYYY-MM-DD` → `stage` | The business tests on Stage and approves or rejects each feature |
| Production | `main` + approved features → `RP-YYYY-MM-DD` → `main` | Only approved features are released |

## How it protects Production

**1. Every UAT decision is recorded against the exact code.**
The UAT lead records "feature X, version Y, commit Z: passed" (or failed) in the UAT registry, with evidence.
Each decision is a reviewed pull request, and only named approvers may make it. If the code changes after UAT,
the approval no longer matches it.

**2. Every release has a manifest.**
The release manager lists which features are in the release and which are rejected.

**3. GitHub checks every release automatically.**
Before an `RP-*` branch can merge into `main`, GitHub Actions checks every commit in the release. Each commit
must belong to a feature version that passed UAT. The release is **blocked** if it contains:
- a feature that failed or has not passed UAT;
- commits that came from `test` or `stage`;
- copies of those commits, made by squash, cherry-pick or rebase;
- any change that cannot be traced to an approved feature.

These checks run on GitHub's servers, not on anyone's laptop. Nobody can skip them, and they give the same result
whoever runs them.

**4. Production deployment needs a final approval.**
After the checks pass, a named reviewer approves the deployment in the GitHub `production` environment.

**5. Everything is recorded.**
Each run produces a tamper-evident audit record and a traceability report. The report answers, for every commit
in Production: which release, which feature, which pull request, which UAT approval and which approver.

## What developers see

Developers can install optional git hooks on their own machine. These hooks warn **immediately** if they merge
`test` into their feature, and stop the push. The warning shows the exact, safe command to undo the merge.

Hooks are only an early warning. Production is protected by the GitHub checks, whether or not hooks are installed.

## Who does what

| Role | Responsibility |
|---|---|
| Developer | Works on `feature/*`; updates from `main` only, never from `test` |
| UAT lead | Records each pass or fail decision in the UAT registry, with evidence |
| Release manager | Builds `RS-*` and `RP-*` branches from approved features; maintains the release manifest |
| Production reviewer | Approves the deployment to Production |
| Security | Owns the list of approvers and the governance scripts |

## When a release is blocked

The check names the reason (for example `TEST_MERGE_DETECTED` or `REJECTED_FEATURE`) and the matching
step in the [operations runbook](operations-runbook.md). Usual fixes are removing the problem from the release
branch, rebuilding it from approved features, or recording a missing UAT decision. History is never rewritten,
and no force push is needed.

## Known limits

- The check works on commits. If test content is copied in with a **hand-edited squash commit message**, it
  is not detected yet. Until a content-level check is added, PR review and UAT on the exact commit cover this case.
- The setup has been tested in full locally. It has **not yet been run on the client's GitHub Enterprise Server**.
  A sandbox trial comes first ([migration-plan.md](migration-plan.md)).
