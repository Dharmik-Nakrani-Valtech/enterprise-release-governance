# How Release Governance Works

A short overview for everyone involved in releases. Technical detail is in
[final-proposal.md](final-proposal.md) and the other documents in this folder. Slides:
`Release-Governance-Overview.pptx`. Live demo: [demo-guide.md](demo-guide.md).

## The problem it solves

All teams share the `test` branch for QA. If a developer accidentally merges `test` into their feature branch,
that branch now also contains other teams' unapproved work, features that failed UAT and temporary test code.
Without a check, all of it could reach Production under the approval of one feature.

**This toolkit makes sure that only code that passed UAT reaches Production, even after such a mistake.**

## The release process (unchanged)

```mermaid
flowchart LR
    M[main] --> F[feature branch]
    F -->|QA| T[test]
    S[stage] -->|cut from| RS[RSDDMMYYYY]
    F -->|selected features| RS
    RS -->|UAT| S
    M -->|cut from| RP[RPDDMMYYYY]
    F -->|UAT-approved features| RP
    RP -->|Production| M
```

| Step | Branch | What happens |
|---|---|---|
| Develop | `main` → feature branch | A developer builds a feature. Any branch name works (for example `feature_us_2401345`) |
| QA | feature → `test` | The feature is tested together with other teams' work |
| UAT | `stage` + selected features → `RSDDMMYYYY` → `stage` | The release branch is cut from `stage`. The business tests on Stage and approves or rejects each feature |
| Production | `main` + approved features → `RPDDMMYYYY` → `main` | The release branch is cut from `main`. Only approved features are released |

Release branches are named `RS` or `RP` plus the release date as `DDMMYYYY`, for example `RS16122026` and
`RP14122026`. An optional suffix is allowed: `RP14122026_HOTFIX`.

## How a change travels to Production

```mermaid
flowchart LR
    D["1. Develop<br/>feature branch from main"] --> Q["2. QA<br/>tested together on test"]
    Q --> U["3. UAT on Stage<br/>pass or fail recorded per commit"]
    U --> B["4. Build release<br/>RP branch + manifest"]
    B --> G{"GitHub check<br/>every commit passed UAT?"}
    G -->|yes| A["5. Approve<br/>named reviewer"]
    A --> P["6. Production<br/>only approved code"]
    P --> E["7. Evidence<br/>who approved what + audit log"]
    G -->|no| X["Blocked<br/>reason + fix step; rebuild and check again"]
    X -.-> B
    ACC["Accident: test merged into a feature"] -.->|"hook warns early (optional)"| D
    ACC -.->|"skipped? still caught"| G
```

Every release passes one automatic gate in GitHub. If the answer is "no", the release cannot merge, whether or
not the developer's hook ran. Source: [diagrams/client-flow.mmd](../diagrams/client-flow.mmd).

## How it protects Production

**1. Every UAT decision is recorded against the exact code.**
The UAT lead records "feature X, version Y, commit Z: passed" (or failed) in the UAT registry, with evidence.
Each decision is a reviewed pull request, and only named approvers may make it. If the code changes after UAT,
the approval no longer matches it.

**2. Every release has a manifest.**
The release manager lists which features are in the release and which are rejected.

**3. GitHub checks every release automatically.**
Before an `RP[0-9]*` branch can merge into `main`, GitHub Actions checks every commit in the release. Each commit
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
| Developer | Works on a feature branch; updates from `main` only, never from `test` or `stage` |
| UAT lead | Records each pass or fail decision in the UAT registry, with evidence |
| Release manager | Cuts `RSDDMMYYYY` from `stage` and `RPDDMMYYYY` from `main`, merges the selected or approved features; maintains the release manifest |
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
