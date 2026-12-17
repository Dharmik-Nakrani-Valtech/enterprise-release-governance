# Code Flow: What Runs When, and What You Manage

This page answers three questions:
- which file runs, and when;
- what each run checks;
- which files people edit by hand.

Everything below comes from the workflow files in [.github/workflows/](../.github/workflows/) and the hooks in
[.githooks/](../.githooks/).

## 1. The big picture

```mermaid
flowchart TD
    subgraph PEOPLE["People edit (by pull request)"]
        MAN["release-manifest.yaml<br/>Release manager"]
        REG["uat-registry.json<br/>UAT lead"]
        APP["uat-approvers.json<br/>Security"]
    end

    subgraph LAPTOP["Developer laptop (optional)"]
        PM[".githooks/post-merge<br/>after git merge: warns"]
        PP[".githooks/pre-push<br/>before git push: blocks"]
    end

    subgraph GH["GitHub Actions (automatic, required)"]
        PRV["pr-validation.yml<br/>every PR"]
        MV["manifest-validation.yml<br/>manifest changed"]
        UV["uat-validation.yml<br/>registry changed"]
        RV["release-validation.yml<br/>RS[0-9]* / RP[0-9]* push, PR to stage or main"]
        PG["production-gate.yml<br/>PR to main, push to main"]
        AP["audit-publish.yml<br/>after every workflow above"]
        GR["governance-record.yml<br/>manual button"]
    end

    PM & PP --> DTM["scripts/detect_test_merge.py"]
    PRV --> DTM
    PRV --> VM["scripts/validate_manifest.py"]
    PRV --> VU["scripts/validate_uat_registry.py"]
    PRV --> VR["scripts/validate_release.py"]
    PRV --> CH["scripts/check_hooks.py --verify-lock"]
    MV --> VM & VR
    UV --> VU
    RV --> VR
    PG --> VU & VR
    PG --> VC["scripts/verify_release_certificate.py"]
    PG --> BT["scripts/build_traceability.py"]
    PG --> DEP["deploy/deploy.sh"]
    PG & AP & GR --> CA["scripts/create_audit_report.py"]

    MAN & REG & APP -.->|read by| VR
    VR --> VRC["scripts/verify_release_contents.py<br/>(the commit-by-commit proof)"]
```

All scripts share one library, `scripts/governance_common.py`: safe file loading, read-only git access and the
audit logger.

## 2. What runs when

### On the developer's laptop (optional, early warning only)

| When | File that runs | What it does | Result |
|---|---|---|---|
| After `git merge` or `git pull` | `.githooks/post-merge` → `scripts/detect_test_merge.py` | Checks whether `test`, `stage` or `RS[0-9]*` was merged in | Warning with the exact undo command. Never blocks |
| Before `git push` | `.githooks/pre-push` → `scripts/detect_test_merge.py` | Same check, plus direct pushes to protected branches | **Push blocked** |
| Every hook run | `.githooks/_hook_audit.sh` | Writes one line to `.git/release-governance/hook-audit.jsonl` | Local log only, never evidence |

The hooks run only after `git config core.hooksPath .githooks`. If they are skipped, nothing changes for
Production: the GitHub checks below always run.

### In GitHub (automatic and required)

| When | Workflow | Scripts, in order | Blocks |
|---|---|---|---|
| **Any PR** opened or updated | `pr-validation.yml` | 1. `detect_test_merge.py --check-branches` (is this branch flow allowed?)<br/>2. `detect_test_merge.py` (does the PR carry `test` content?)<br/>3. `validate_manifest.py`<br/>4. `validate_uat_registry.py` (append-only, approvers)<br/>5. `validate_release.py` (data cross-check)<br/>6. `check_hooks.py --verify-lock`, then all tests | The PR merge |
| PR or push that **changes the manifest** | `manifest-validation.yml` | `validate_manifest.py`, then `validate_release.py` | The PR merge |
| PR or push that **changes the UAT registry or approvers** | `uat-validation.yml` | `validate_uat_registry.py --submitter <PR author>` | The PR merge (also stops self-approval) |
| Push to **`RS[0-9]*` or `RP[0-9]*`**, or a PR to `stage` or `main` | `release-validation.yml` | `validate_release.py --verify-git`, which calls `verify_release_contents.py` | The release PR |
| **PR to `main`** (the RP release) | `production-gate.yml`, job `gate` | 1. `validate_uat_registry.py` against the previous `main`<br/>2. `validate_release.py --verify-git` (writes the certificate)<br/>3. `verify_release_certificate.py` (independent re-check)<br/>4. `build_traceability.py --pre-deployment`<br/>5. `create_audit_report.py` (records the gate decision) | Merge to `main` |
| **Push to `main`** (after the RP merge) | `production-gate.yml`, `gate` then `deploy` | `gate` again, then waits for the **production reviewer's approval**, then:<br/>1. check the commit is exactly the gated one<br/>2. `validate_release.py` against the current registry<br/>3. `deploy/deploy.sh <sha>`<br/>4. `build_traceability.py` (final, with the deployment)<br/>5. `create_audit_report.py` (records the deployment) | The deployment |
| **After any** workflow above finishes (pass or fail) | `audit-publish.yml` | `create_audit_report.py`: collects all events, checks the hash chain, publishes the report | Reports `AUDIT_GAP` if a run left no evidence |
| Called as a job from the **release-branch CI** (`ci-release-branch.yml` in the application repository) | `governance-checks.yml` (reusable) | Branch guard (`detect_test_merge.py --check-branches`), test merge detection (`detect_test_merge.py`), release validation (`validate_release.py`). See [release-ci-integration.md](release-ci-integration.md) | The release PR |
| **Someone presses "Run workflow"** | `governance-record.yml` | `create_audit_report.py --append` with the logged-in GitHub user | Records a manual decision, such as a recovery or an exception |

The two checks that decide a release, `release-validation.yml` and `production-gate.yml`, run the scripts and
the approver list from the trusted base commit (`.governance-tools/`), never from the branch under review. A PR
therefore cannot weaken the gate that judges it. `audit-publish.yml` and `governance-record.yml` also run only
trusted code from `main`. The PR-level checks (`pr-validation`, `manifest-validation`, `uat-validation`) run the
PR's own copy, so any change to `scripts/` also needs a CODEOWNERS review by release managers and Security.

## 3. One release, start to finish

```mermaid
sequenceDiagram
    autonumber
    actor Dev as Developer
    actor UAT as UAT lead
    actor RM as Release manager
    actor Rev as Production reviewer
    participant GH as GitHub Actions

    Dev->>Dev: git merge / git push (hooks: post-merge, pre-push)
    Dev->>GH: PR feature → test
    GH->>GH: pr-validation.yml (detect_test_merge.py ...)
    RM->>GH: RSDDMMYYYY cut from stage + features + manifest, PR → stage
    GH->>GH: release-validation.yml (validate_release.py)
    UAT->>GH: PR adding the PASSED / FAILED decision to uat-registry.json
    GH->>GH: uat-validation.yml (validate_uat_registry.py)
    RM->>GH: RPDDMMYYYY cut from main + approved features + manifest, PR → main
    GH->>GH: release-validation.yml + production-gate.yml (gate)
    RM->>GH: merge the RP PR
    GH->>Rev: production environment asks for approval
    Rev->>GH: approve
    GH->>GH: re-check, deploy/deploy.sh, traceability
    GH->>GH: audit-publish.yml (after every run)
```

## 4. Files people manage by hand

These are the **only** files edited as part of normal releases. Each change is a pull request, reviewed by the
owner in [CODEOWNERS](../.github/CODEOWNERS).

| File | Who | When | What they change |
|---|---|---|---|
| `release-data/uat-registry.json` | **UAT lead** | After each UAT decision on Stage | **Add** one entry: feature, version, commit SHA, PASSED or FAILED, approver, date, evidence. Never edit or delete old entries (rejected by `validate_uat_registry.py`) |
| `release-data/release-manifest.yaml` | **Release manager** | For each RS and RP release | `release_id`, approved features (with commit SHA and approval), rejected features, and `uat_registry_sha256` (the registry pin, runbook RB-12) |
| `release-data/uat-approvers.json` | **Security** | When an approver joins, leaves or changes features | Who may approve which features |

### Set up once, then rarely changed

| File | Who | When |
|---|---|---|
| `deploy/deploy.sh` | Platform engineering | Once: copy `deploy.sh.example` and connect the real deployment tool. Until then, deployments fail closed |
| `.github/CODEOWNERS` | Platform engineering | When teams change |
| GitHub settings (rulesets, required checks, `production` environment) | Platform engineering | Once, following [branch-protection.md](branch-protection.md). These are settings, not files |
| `.githooks/*` and `.githooks/hooks.lock.json` | Platform engineering | When a hook changes: edit it, run `python scripts/check_hooks.py --write-lock`, commit both |
| `scripts/`, `schemas/`, `.github/workflows/`, `requirements.txt` | Release managers + Security | Only to change the rules themselves, through a reviewed PR. Tests must pass |

### Never edited by hand

| What | Made by | Where |
|---|---|---|
| Audit events (`*.jsonl`) and audit reports | Scripts in CI | Artifacts of each GitHub Actions run (kept 400 days) |
| Release certificate, traceability reports (JSON, Markdown, CSV) | `validate_release.py`, `build_traceability.py` | Same artifacts |
| Hook log `.git/release-governance/hook-audit.jsonl` | The hooks | The developer's own clone; not evidence |

## 5. Commands people run by hand (optional)

| Who | Command | Why |
|---|---|---|
| Developer, once per clone | `git config core.hooksPath .githooks` then `python scripts/check_hooks.py --self-test` | Turn on the early warning and prove it works |
| Anyone, before trusting a local result | `python scripts/check_clone_state.py` | Is this clone in step with GitHub (no stale or local-only data)? |
| Release manager, before building a release | `python scripts/check_feature_records.py --repo <app clone> --registry <registry>` | Which features are ready (UAT passed), which are not |
| Release manager, before opening the RP PR | `python scripts/validate_release.py --verify-git --base-ref origin/main --release-ref <RP branch>` | The same check GitHub runs, so there are no surprises |
| Release manager, after a recovery | "Run workflow" on **Governance Record** | Records the decision under their GitHub login |

## 6. Which script uses which

```mermaid
flowchart LR
    VR[validate_release.py] --> VM[validate_manifest.py]
    VR --> VU[validate_uat_registry.py]
    VR --> VRC[verify_release_contents.py]
    VR --> RM[reverse_merge.py]
    BT[build_traceability.py] --> VM & VU
    CFR[check_feature_records.py] --> VM & VU & VRC
    CFR --> DTM[detect_test_merge.py]
    DTM --> RM
    VM & VU & VRC & DTM & RM & BT & CFR --> GC[governance_common.py]
    VC[verify_release_certificate.py] & CH[check_hooks.py] & CCS[check_clone_state.py] & CA[create_audit_report.py] --> GC
```

`demo/` (demo scripts) and `tests/` never run in Production. GitHub runs the tests on every PR.
