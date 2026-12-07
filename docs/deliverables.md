# Deliverables

Index of the deliverables for the release governance hardening. Each item links to its source of truth;
nothing here repeats what those files define. The overview is [final-proposal.md](final-proposal.md).

| # | Deliverable | Where |
|---|---|---|
| 1 | Updated repository tree | [§1](#1-repository-tree) |
| 2 | Updated architecture diagrams | [architecture.md](architecture.md), [final-proposal.md §4](final-proposal.md#4-updated-architecture), [diagrams/](../diagrams/) |
| 3 | Updated Mermaid diagrams | [architecture.mmd](../diagrams/architecture.mmd), [release-flow.mmd](../diagrams/release-flow.mmd), [deployment-flow.mmd](../diagrams/deployment-flow.mmd), [traceability.mmd](../diagrams/traceability.mmd), [release-integrity.mmd](../diagrams/release-integrity.mmd) (new), [hook-framework.mmd](../diagrams/hook-framework.mmd) (new) |
| 4 | Updated Python code | [scripts/](../scripts/): 13 modules, all read-only through `GitRepo` (§2) |
| 5 | Updated hook scripts | [.githooks/pre-push](../.githooks/pre-push), [.githooks/post-merge](../.githooks/post-merge), [.githooks/_hook_audit.sh](../.githooks/_hook_audit.sh), [.githooks/hooks.lock.json](../.githooks/hooks.lock.json) |
| 6 | Updated GitHub Actions | [.github/workflows/](../.github/workflows/): 7 workflows (§3) |
| 7 | Release manifest schema | [schemas/release-manifest.schema.json](../schemas/release-manifest.schema.json): release id, approved features with approval metadata (`uat_entry_id`, `approved_by`, `approved_at`, `evidence`), rejected features, registry pin |
| 8 | UAT registry schema | [schemas/uat-registry.schema.json](../schemas/uat-registry.schema.json): feature, version, branch, commit SHA, status, approver, timestamp, evidence; append-only enforced by `validate_uat_registry.py`. The approver allow-list (`uat-approvers.json`) is validated in code (`validate_approvers_data`); it has no JSON Schema file |
| 9 | Audit framework | [audit-framework.md](audit-framework.md) |
| 10 | Hook health framework | [hook-framework.md §2–3](hook-framework.md), `scripts/check_hooks.py` |
| 11 | Hook validation framework | [hook-framework.md §4–5](hook-framework.md) (lock verified in PR Validation, self-test, audit records) |
| 12 | Release validation framework | [§4](#4-release-validation-framework), [release-integrity-verification.md](release-integrity-verification.md), [traceability-model.md](traceability-model.md) |
| 13 | Failure recovery procedures | [failure-analysis.md](failure-analysis.md) (Failure / Detection / Prevention / Recovery for 12 modes), recovery map `RECOVERY_RUNBOOK` (every block names its RB entry) |
| 14 | Operational runbook | [operations-runbook.md](operations-runbook.md): RB-01 to RB-16 and scenario walkthroughs |
| 15 | Migration plan | [migration-plan.md](migration-plan.md) |
| 16 | Executive recommendation (hook-only vs centralized vs hybrid) | [executive-recommendation.md](executive-recommendation.md) |

Supporting documents:
- [code-review.md](code-review.md): KEEP/MODIFY/REMOVE/ADD review, Tasks 1–10;
- [governance-enhancements.md](governance-enhancements.md): controls C-01 to C-48 and acceptance A1–A19;
- [security-review.md](security-review.md), [multi-repository-support.md](multi-repository-support.md),
  [release-process.md](release-process.md), [branch-protection.md](branch-protection.md).

## 1. Repository tree

`[new]` = not on `main` before this work; `[updated]` = changed. Generated from git.

```text
enterprise-release-governance/
├── .gitattributes  [new]
├── .gitignore  [updated]
├── README.md  [updated]
├── requirements.txt
├── .githooks/            developer safety hooks (advisory)
│   ├── _hook_audit.sh  [new]
│   ├── hooks.lock.json  [new]
│   ├── post-merge  [updated]
│   └── pre-push  [updated]
├── .github/            CODEOWNERS + central controls
│   └── CODEOWNERS  [updated]
├── .github/workflows/
│   ├── audit-publish.yml  [updated]
│   ├── governance-record.yml  [new]
│   ├── manifest-validation.yml  [updated]
│   ├── pr-validation.yml  [updated]
│   ├── production-gate.yml  [updated]
│   ├── release-validation.yml  [updated]
│   └── uat-validation.yml  [updated]
├── demo/            client demo + acceptance runner
│   ├── explain_report.py  [updated]
│   ├── run_acceptance.py  [new]
│   ├── setup_demo.py  [updated]
│   └── tamper_audit.py
├── deploy/            deployment integration contract
│   ├── README.md  [new]
│   └── deploy.sh.example  [new]
├── diagrams/            Mermaid
│   ├── architecture.mmd  [updated]
│   ├── deployment-flow.mmd  [updated]
│   ├── hook-framework.mmd  [new]
│   ├── release-flow.mmd  [updated]
│   ├── release-integrity.mmd  [new]
│   └── traceability.mmd  [updated]
├── docs/
│   ├── Release-Governance-Client.pptx
│   ├── architecture.md  [updated]
│   ├── audit-framework.md  [new]
│   ├── branch-protection.md  [updated]
│   ├── code-review.md  [new]
│   ├── executive-recommendation.md  [new]
│   ├── failure-analysis.md  [updated]
│   ├── final-proposal.md  [new]
│   ├── governance-enhancements.md  [new]
│   ├── hook-framework.md  [new]
│   ├── migration-plan.md  [new]
│   ├── multi-repository-support.md  [new]
│   ├── operations-runbook.md  [updated]
│   ├── release-integrity-verification.md  [new]
│   ├── release-process.md  [updated]
│   ├── security-review.md  [updated]
│   ├── traceability-model.md  [new]
│   └── workflow.md  [updated]
├── release-data/            governance data (authoritative)
│   ├── release-manifest.yaml  [updated]
│   ├── uat-approvers.json  [new]
│   └── uat-registry.json
├── schemas/            data contracts
│   ├── release-manifest.schema.json  [updated]
│   └── uat-registry.schema.json  [updated]
├── scripts/            validation engine (read-only)
│   ├── build_traceability.py  [updated]
│   ├── check_clone_state.py  [new]
│   ├── check_feature_records.py  [new]
│   ├── check_hooks.py  [new]
│   ├── create_audit_report.py  [updated]
│   ├── detect_test_merge.py  [updated]
│   ├── governance_common.py  [updated]
│   ├── reverse_merge.py  [new]
│   ├── validate_manifest.py  [updated]
│   ├── validate_release.py  [updated]
│   ├── validate_uat_registry.py  [updated]
│   ├── verify_release_certificate.py  [new]
│   └── verify_release_contents.py  [updated]
└── tests/            pytest suite: 247 tests
    ├── conftest.py  [updated]
    ├── test_central_governance.py  [new]
    ├── test_client_process.py  [new]
    ├── test_failure_modes.py  [new]
    ├── test_governance_hardening.py  [new]
    ├── test_hook_reliability.py  [new]
    ├── test_manifest_validation.py
    ├── test_multi_clone.py  [new]
    ├── test_release_integrity.py  [new]
    ├── test_release_validator.py  [updated]
    ├── test_reverse_merge.py  [new]
    ├── test_security_hardening.py  [new]
    ├── test_traceability.py  [new]
    └── test_uat_validation.py  [updated]
```

Removed: `audit/sample-audit-report.json` and `audit/sample-traceability-report.json`. They were hand-maintained,
stale-format files that looked like evidence (see §6). `docs/Release-Governance-Client.pptx` predates this work and is **stale**. Use `final-proposal.md` until it is
regenerated.

## 2. Python modules

| Module | Role |
|---|---|
| `governance_common.py` | Read-only `GitRepo` (allow-list; ignores replace refs, grafts and redirecting env; central ref policy), `AuditLogger`, recovery map, shared helpers |
| `validate_manifest.py` / `validate_uat_registry.py` | Schema, conflicts, append-only history, segregation of duties, approver allow-list |
| `validate_release.py` | Cross-validation of manifest and registry (approval metadata, pin, target), then the git proof |
| `verify_release_contents.py` | Commit-set proof, rules 1–10, per-commit certificate |
| `verify_release_certificate.py` | Independent re-check of the certificate from git alone |
| `detect_test_merge.py` + `reverse_merge.py` | Reverse-merge detection (PR, hooks) and incident records with cleanup status |
| `check_feature_records.py` | Reconciles what was deployed to Stage with what the registry records |
| `build_traceability.py` | Production commit → release → feature → PR → UAT → approver; JSON/Markdown/CSV |
| `check_hooks.py` | Hook health, registration, self-test, lock |
| `check_clone_state.py` | Clone consistency and tampering indicators |
| `create_audit_report.py` | Audit consolidation and integrity check; CI-only manual events |

## 3. Workflows

| Workflow | Trigger | Authority |
|---|---|---|
| `pr-validation.yml` | PRs | Branch flows, reverse merges, data checks, hook lock, unit tests |
| `manifest-validation.yml` | push to `RS-*` / `RP-*`, manifest PRs | Manifest |
| `uat-validation.yml` | registry PRs | Registry: append-only, segregation of duties, allow-list |
| `release-validation.yml` | `RS-*` / `RP-*` | Release proof (target derived from the branch) |
| `production-gate.yml` | PR / push to `main` | Proof, certificate re-check, traceability, environment, re-validation, deploy, final traceability |
| `governance-record.yml` | manual (`workflow_dispatch`, default branch) | Central record of manual decisions |
| `audit-publish.yml` | after every governance workflow | Consolidated, integrity-verified audit evidence |

## 4. Release validation framework

A release is accepted only when every layer passes, in this order. Each layer fails closed:

| Layer | Checks | Implementation |
|---|---|---|
| 1. Data | Manifest and registry schema; conflicts; append-only history; approver allow-list; segregation of duties | `validate_manifest.py`, `validate_uat_registry.py` |
| 2. Decisions | Every released feature exists and its latest UAT decision is PASSED (FAILED, REVOKED, PENDING or expired blocks); approval metadata matches the registry; registry pin; target environment; release id = branch | `validate_release.py` (`cross_validate`) |
| 3. Content | Release = Approved − Rejected − Foreign test artifacts (+ assembly merges, governance commits), rules 1–10, including Stage deployment, cherry-picks and rebased copies | `verify_release_contents.py` |
| 4. Proof | Per-commit certificate, re-checked from git: coverage, claims, exclusion, freshness | `verify_release_certificate.py` |
| 5. Traceability | Every production commit → release → feature → PR → UAT → authorised approver | `build_traceability.py` |
| 6. Deployment | Re-validate against the newest registry; deployed SHA = gated SHA; final traceability | deploy job |

Every block carries its error codes, the `recovery` reference (RB-xx) and an audit event.

## 5. Verification status

`python demo/run_acceptance.py` passes 245 of 247 tests locally. The other 2 are the expected failures for known
gap G1 (edited squash message), reported as `OPEN`. Acceptance A1–A19 pass. M1 (run on the client GHES) and M2
(sign-off) are manual and still open.

## 6. Removed files

| File | Why removed exactly | Replacement |
|---|---|---|
| `audit/sample-audit-report.json` | Hand-maintained and looks like evidence, but is not from any run. It uses the old `release/*` branch names, and cannot be edited without breaking its event hashes (an edit during the review invalidated a stored hash and was reverted). It drifts from the real format with every change | Real reports from `demo/setup_demo.py` runs or a CI artifact; format in `audit-framework.md` |
| `audit/sample-traceability-report.json` | Stale format: no `commits` (per-production-commit chain), no `summary`, no approver authorisation. An auditor reading it would see a report the tool no longer produces | Real `traceability.json` / `.md` / `-commits.csv` from `--report-dir`; format in `traceability-model.md` |

