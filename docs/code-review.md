# Complete Code Review - KEEP / MODIFY / REMOVE / ADD

Scope: every tracked and new file on branch `governance-hardening` (2026-12-07), reviewed against the
client process (`feature/* → test` QA, `RS-* → stage` UAT, `RP-* → main` Production) and the primary
objectives. "Done" means changed and tested in this branch, not yet committed. "Open" means not yet built.

Requirement keys used below:

| Key | Objective |
|---|---|
| O1 | Only approved features reach Production |
| O2 | Failed-UAT features are blocked |
| O3 | Reverse merges (`test`/`stage`/`RS-*` → feature or release branch) are detected |
| O4 | Missing hooks are detected |
| O5 | Broken hooks are detected |
| O6 | Incorrect hook installation is detected |
| O7 | Fresh clones are supported |
| O8 | Release managers can validate independently |
| O9 | Audit evidence exists |
| O10 | Governance works with or without hooks |
| O11 | Central validation is authoritative (hooks are developer safety controls only) |

## Summary

| Classification | Items |
|---|---|
| KEEP | engine core (release check, validators, reconciliation, common library), schemas, tests, gate and release-validation design, demo and acceptance tooling, deploy contract, `.gitattributes`, docs and diagrams |
| MODIFY - done in this branch | release check, release/UAT/manifest validators, detector, manifest schema, production gate, release validation, `pre-push` hook (incl. executable bit), sample manifest, docs (RS/RP, overclaims) |
| MODIFY - open | trusted tooling in `pr-validation`, `uat-validation`, `manifest-validation`; online traceability in the gate; `post-merge` hook; action SHA pinning; hashed dependency lock; CODEOWNERS additions; client deck; `tamper_audit.py` recompute mode; two stale doc lines; registry pin required in schema |
| REMOVE | hand-maintained sample audit files, a no-op `.gitignore` line, the misleading "required" claim in `uat-validation.yml` |
| ADD (10) | hook health check (O4-O6), central audit validation, content-level check (G1), release-record location, authority guard test, workflow lint, dependency automation, rollback policy, approver identity check, audit anchoring |

Highest-risk open items, in order:
1. **G1 - content under a new commit identity** (squash with an edited message, or a custom-message merge
   followed by a reset of `test`) still reaches an approved feature undetected. O1/O3 are not guaranteed until closed.
2. **Server-side enforcement never executed on GitHub** (M1). Until rulesets and required checks are proven in a
   sandbox, O11 is a design, not a fact.
3. **Hook health is not detected at all** (O4-O6 unmet).
4. **`uat-validation.yml` and `pr-validation.yml` run code and data from the PR under review**, so a PR can weaken
   the checks that report on it (mitigated by CODEOWNERS and by the gate, which uses trusted tooling).
5. **Release records on shared branches** conflict on `stage` with more than one RS branch (process blocker).

---

## 1. Validation engine (`scripts/`)

### KEEP - `scripts/verify_release_contents.py`
- **Value:** the core release check: `Release = Approved − Excluded − Shared-branch artifacts`, computed over the
  commit graph. Detects contaminated approvals, Test artifacts, unattributed commits, cherry-picks (patch-id),
  manual merge resolutions, merges/squashes of shared branches by message, and (new) approvals never deployed to Stage.
- **Why keep:** it is the only control that works on *what is actually in the release*, independent of how it got
  there. Read-only, deterministic, fresh-clone safe.
- **Satisfies:** O1, O2, O3, O7, O10.
- **Done in this branch:** shared branches = `test`, `stage`, `RS-*`; governance commits limited to the three exact
  data files (attack c); `strict_merges` default on (attack b); message rule (attacks a, d, i); squash-into-test
  exemption limited to test-direct copies (attack j); `UNTESTED_APPROVAL` Stage binding.
- **Open:** G1 (see ADD-3).

### KEEP - `scripts/validate_release.py`
- **Value:** orchestrates manifest ↔ registry cross-check, decision table per feature, git verification, registry pin.
- **Satisfies:** O1, O2, O8, O9.
- **Done:** RS/RP targets (`SELECTED_FOR_UAT` on stage), `--expected-target`, `--release-actor` identity and
  creator/approver segregation (attack e), approver allow-list, `NEWER_FAILURE` on parsed times, missing shared
  refs fail closed.

### KEEP - `scripts/validate_uat_registry.py`
- **Value:** schema, conflicts, append-only history vs. baseline, back-dating per feature, self-approval, approver
  allow-list.
- **Satisfies:** O1, O2, O9 (integrity of the approval ledger).

### KEEP - `scripts/validate_manifest.py`
- **Value:** schema and semantic checks; now enforces `release_id == release_branch` and RS→stage / RP→production.
- **Satisfies:** O1, O8.

### KEEP - `scripts/detect_test_merge.py`
- **Value:** branch-flow policy (`FORBIDDEN_BRANCH_FLOW`) and reverse-merge detection on PRs, before any release
  exists; also the engine behind the hooks.
- **Satisfies:** O3, O10.
- **Done:** RS/RP branch policy matrix (18 tested flows), `stage`/`RS-*` patterns, default-message squash detection.

### KEEP - `scripts/check_feature_records.py` (new)
- **Value:** two-repository reconciliation - what was deployed to Stage vs. what was recorded; readiness
  `READY` / `RELEASED` / `NOT_READY`.
- **Satisfies:** O8 (release managers validate independently), O2.
- **Done:** rewritten for Stage; false "untested" for released features (attack g) and newest-pending blocking the
  manifest version (attack h) fixed.

### KEEP - `scripts/governance_common.py`
- **Value:** read-only `GitRepo` (allow-listed commands), strict YAML loader (duplicate keys rejected), atomic
  writes, hash-chained `AuditLogger`, uniform exit codes.
- **Satisfies:** O7, O9, safety of tooling.
- **Open (ADD-10):** the audit chain can be fully recomputed by anyone who can rewrite the file; anchor its head.

### KEEP - `scripts/create_audit_report.py`
- **Value:** consolidates and verifies audit chains; `--require-events` fails when expected events are missing.
- **Satisfies:** O9. **Done:** unused import removed.

### MODIFY - `scripts/build_traceability.py`
- **Existing issue:** online PR verification runs only when `--github-repository` is passed. Neither gate call
  passes it, so in CI the chain is always built in *offline* mode: PR numbers are copied from the manifest and
  registry, never confirmed. The `pull-requests: read` permission granted to both jobs is therefore unused.
- **Risk:** "Production commit → PR → approval" looks verified in the report but is self-declared data (O9 weaker
  than claimed).
- **Recommended change:** pass the repository in both calls and fail when the API is unreachable for production.
- **Updated implementation:**
  ```yaml
  python "$TOOLS/build_traceability.py" --manifest "$MANIFEST" --registry "$REGISTRY" \
    --repo . --production-ref "$PRODUCTION_REF" --pre-deployment \
    --github-repository "$GITHUB_REPOSITORY" \
    ...
  ```
  and set `GITHUB_API_URL` from `${{ github.api_url }}` (GitHub Enterprise Server uses `https://<host>/api/v3`).

---

## 2. Data contracts (`schemas/`, `release-data/`)

### KEEP - `schemas/uat-registry.schema.json`
- **Value:** machine-checked shape of every UAT decision (SHA, approver, evidence digests, comments for FAILED).
- **Satisfies:** O1, O2, O9.

### KEEP + MODIFY (done) - `schemas/release-manifest.schema.json`
- **Existing issue (fixed):** `release/*` naming, `integration_branches: [test]` only, `strict_merges` default off.
- **Done:** RS/RP patterns with optional suffix, `integration_branch_patterns`, `uat_branches`, production requires
  `change_ticket` and `RP-` id, stage requires `RS-` id, `strict_merges` default true.
- **Open (minor):** `uat_registry_sha256` is required only through the `--require-registry-pin` flag. Make it
  required for `target_environment: production` in the schema's `allOf` so the rule cannot be lost by a workflow edit.

### KEEP - `release-data/release-manifest.yaml`, `uat-registry.json`, `uat-approvers.json`
- **Value:** working sample data that passes strict production options (guarded by a test).
- **Risk to manage:** they are demo values (example evidence URLs, example approvers). At rollout, replace them
  with seed data. The registry must start empty or with real decisions only.

---

## 3. Central workflows (`.github/workflows/`)

### KEEP + MODIFY (done) - `production-gate.yml`
- **Value:** the authoritative control for `main`: trusted tooling from the PR base, registry append-only and
  approvers, release check with registry pin, traceability, environment-protected deploy with SHA identity and
  pre-deploy re-verification.
- **Satisfies:** O1, O2, O9, O11.
- **Done:** per-PR concurrency (a waiting deployment no longer blocks all gates), approvers from the trusted base
  (#7), `--expected-target production`, `--release-actor`, `pull-requests: read` on deploy.
- **Open:** online traceability (above); a separate, named *Audit validation* step (ADD-2); actions pinned to SHAs.

### KEEP + MODIFY (done) - `release-validation.yml`
- **Value:** release check on every `RS-*`/`RP-*` push and every PR into `stage`/`main`.
- **Satisfies:** O1, O3, O11.
- **Done:** RS/RP triggers, target derived from the branch, trusted approvers, release actor.

### MODIFY (open) - `pr-validation.yml`
- **Existing issue:** all four jobs run `scripts/` and `requirements.txt` **from the PR head**. A PR into `test` that
  edits `detect_test_merge.py` can make its own `test-merge-detection` check pass.
- **Risk:** O11 - the check on `test` is not authoritative. Mitigated (not removed) by CODEOWNERS on `scripts/`
  and by the gate re-checking everything before Production.
- **Recommended change:** the same trusted-tooling checkout as the gate for `branch-policy`,
  `test-merge-detection` and `governance-data`; `unit-tests` keeps running the PR's own code (that is its purpose).
- **Updated implementation:** add to each of the three jobs
  ```yaml
  - uses: actions/checkout@v4
    with:
      ref: ${{ github.event.pull_request.base.sha }}
      path: .governance-tools
      sparse-checkout: |
        scripts
        schemas
        release-data
        requirements.txt
      persist-credentials: false
  ```
  and call `python .governance-tools/scripts/...` with `--approvers .governance-tools/release-data/uat-approvers.json`.
- **Done in this branch:** shared-branch patterns (`test`, `stage`, `RS-*`) in detection; RS/RP targets treated as
  blocking for data errors.

### MODIFY (open) - `uat-validation.yml`
- **Existing issue:** runs the PR's own validator and reads the approver allow-list from the PR. Header says
  "Required status check on main", but the workflow is path-filtered, and branch-protection.md (correctly) says
  path-filtered workflows must not be required (a skipped required check blocks merges).
- **Risk:** a PR can add an approver and use it in the same change *for this check* (the gate catches it, but the
  check shown to reviewers is green); conflicting documentation causes misconfigured rulesets.
- **Recommended change:** trusted tooling and approvers from the PR base; fix the header comment (REMOVE-3).

### MODIFY (open) - `manifest-validation.yml`
- **Existing issue:** path-filtered and runs PR code; its cross-check runs without git verification, so it adds
  little beyond `governance-data` and the gate.
- **Recommended change:** keep it as the named *Manifest Validation* control (the requirement names it), but run it
  with trusted tooling on every PR into `stage`/`main` (no path filter) so it can be required. Done: RS/RP push triggers.

### KEEP + MODIFY (open) - `audit-publish.yml`
- **Value:** consolidates audit events of every governance run (passed or blocked) into a 400-day artifact;
  reports `AUDIT_GAP` when a run produced no events.
- **Satisfies:** O9.
- **Existing issue:** detective only (runs after the fact via `workflow_run`), and the consolidated chain head is not
  stored anywhere outside the artifact.
- **Recommended change:** write the chain head digest to the job summary and to the SIEM/archive at publish time
  (ADD-10). It must stay non-blocking by design; blocking audit validation belongs in the gate (ADD-2).

### MODIFY (open) - all workflows: action pinning
- **Existing issue:** `actions/checkout@v4`, `setup-python@v5`, `upload-artifact@v4`, `download-artifact@v4` are tag
  references. **Risk:** supply-chain change of a governance control without review (T13).
- **Change:** pin to full commit SHAs with the tag as a comment; let Dependabot propose updates (ADD-7).

---

## 4. Developer safety controls (`.githooks/`)

Principle (O11): hooks are **developer safety controls**, never production governance controls. No workflow may
depend on a hook, a hook result or hook-written data. Proven by `test_scenario_d_hooks_removed_ci_still_blocks`.

### KEEP + MODIFY (done) - `.githooks/pre-push`
- **Value:** stops the most common mistake before it leaves the workstation, with recovery instructions.
- **Satisfies:** O10 (early warning), developer experience.
- **Done:** default shared branches `test stage RS-*`; protects `feature/*`, `bugfix/*`, `hotfix/*`, `RS-*`, `RP-*`
  pushes; `set -f` so `RS-*` is not expanded as a file glob; shell fallback tested against a real remote.
- **Done:** **executable bit** - both hooks were committed as `100644`, so git ignored them on every clone
  ("hint: hook was ignored"). Fixed and guarded by `test_hooks_are_executable`.

### MODIFY (done) - `.githooks/post-merge`
- **Existing issue:** default shared branches still `test` only; only `feature/*` checked; no `set -f`; the
  fallback writes JSON with `printf` and an unescaped commit subject, so a subject containing `"` produces an
  invalid line in the local log.
- **Risk:** a merge of `stage` or an `RS-*` branch gives no warning; the local log becomes unreadable.
- **Updated implementation (done):** same shared branches and branch cases as `pre-push`, `set -f`, and the
  hand-built JSON replaced by the shared, escaping `_hook_audit.sh` record (tested with a `"` in a branch name).

---

## 5. Demo and acceptance tooling (`demo/`)

### KEEP - `demo/setup_demo.py`
- **Value:** reproducible client demo: four teams, shared Test, two RS Stage releases, RP releases correct /
  contaminated / pending / revert cleanup, a local `origin`, and a separate governance repository.
- **Done:** rebuilt on the client process; every documented step re-run and matching.

### KEEP - `demo/run_acceptance.py`
- **Value:** records (not predicts) the acceptance results per criterion with commit and environment; known gaps
  are reported as `OPEN`, never as passed.
- **Satisfies:** "decide on demonstrated results" requirement. **Done:** A10, A11, G1.

### KEEP - `demo/explain_report.py`
- **Value:** plain-language explanation of a report for non-technical reviewers.

### KEEP + MODIFY (open, small) - `demo/tamper_audit.py`
- **Value:** shows that editing one event is detected.
- **Existing issue:** demonstrates only the case the chain catches. **Change:** add a `--recompute` mode that
  rewrites the whole chain and verifies cleanly, to show honestly why anchoring (ADD-10) is needed.

---

## 6. Tests (`tests/`)

### KEEP - all six test files (117 tests: 115 pass, 2 expected failures)
- `test_release_validator.py`, `test_uat_validation.py`, `test_manifest_validation.py`: original scenarios A-D,
  data validation. `test_governance_hardening.py`: multi-team, reconciliation, repeat/interrupt, approvers,
  configuration guards. `test_client_process.py` (new): branch-policy matrix, RS/RP rules, review attacks as
  regression tests, known gaps as `xfail(strict=True)`.
- **Value:** every claim in the docs maps to a test that builds real git repositories.
- **Satisfies:** acceptance evidence for O1-O3, O7-O10.
- **Note:** the suite takes ~2 min on an idle machine (~28 min was observed under heavy load). Consider
  `pytest-xdist` in CI if it grows.

---

## 7. Repository configuration

### KEEP + MODIFY (open) - `.github/CODEOWNERS`
- **Value:** governance data, engine, tests and workflows cannot change without the owning team.
- **Open:** add `/.gitattributes` (it controls the bytes the registry pin hashes) and `/demo/run_acceptance.py`
  (it produces acceptance evidence) under security-engineering / release-managers.

### KEEP (new) - `.gitattributes`
- **Value:** LF line endings for release data, schemas, hooks and scripts, so the registry pin and audit hashes are
  identical on every OS (#16). A Windows checkout with `core.autocrlf=true` previously broke the pin.

### MODIFY (open) - `requirements.txt`
- **Existing issue:** pins only the three direct packages, without hashes; transitive dependencies of `jsonschema`
  (`attrs`, `referencing`, `rpds-py`, `jsonschema-specifications`) float.
- **Risk:** a governance control's behaviour can change without a code change (T13).
- **Change:** a lock file with hashes (`pip-compile --generate-hashes`) and `pip install --require-hashes` in all
  workflows; split runtime and test dependencies.

### REMOVE - `.gitignore` line `.git/release-governance/`
- **Why:** `.git/` is never tracked, so the line has no effect and suggests a control that does not exist.
- **Replacement:** none needed (keep the comment that the hook log is local and non-authoritative elsewhere).

### KEEP - `deploy/README.md`, `deploy/deploy.sh.example`
- **Value:** the deployment contract (deploy exactly the gated SHA); the gate fails closed until it exists.

---

## 8. Documentation and diagrams

### KEEP - `docs/architecture.md`, `docs/branch-protection.md`, `docs/release-process.md`, `docs/security-review.md`, `docs/operations-runbook.md`, `docs/workflow.md`, `docs/failure-analysis.md`, `docs/governance-enhancements.md`, `README.md`, `diagrams/*.mmd`
- **Value:** process, controls, threat model, recovery procedures and the proposal; all updated to RS/RP in this
  branch, with two overclaims corrected (release check "proves"; audit chain "any edit detected").
- **Open (small):** `README.md` line 35 and `docs/failure-analysis.md` line 44 still say "deployed to Test" for the
  reconciliation; it now compares against Stage.
- **Open:** classify hooks as "Developer Safety Controls (non-authoritative)" in the control tables
  (architecture C-12, README, runbook).

### MODIFY (open) - `docs/Release-Governance-Client.pptx`
- **Existing issue:** 15 slides describe the previous model: `release/*` branches, UAT on `test`, "proven
  automatically" in the title, "tamper-evident" without the anchoring caveat, no RS/Stage step, no known gaps.
- **Risk:** the client-facing deck overclaims and contradicts the repository - the main credibility risk in the review.
- **Change:** regenerate from `governance-enhancements.md` after the open decisions; title "checked automatically on
  every release"; add one slide for known gaps and one for the RS/RP flow.

### REMOVE - `audit/sample-audit-report.json`, `audit/sample-traceability-report.json`
- **Why unnecessary:** real evidence is produced by every CI run and by `run_acceptance.py`.
- **Why risky:** hand-maintained files that look like evidence drift from the real format and cannot be edited
  without breaking their hashes. (During this review, renaming a branch inside one event invalidated its
  stored hash; the edit was reverted, so the files are back to the stale `release/*` names.)
- **Replacement:** generate samples from the demo (`setup_demo.py` + one validation run) in a script, or link to a
  CI artifact from the sandbox run (M1).

### REMOVE - "Required status check on main" claim in `uat-validation.yml`
- **Why:** contradicts branch-protection.md; a path-filtered required check blocks every unrelated PR.
- **Replacement:** the registry is validated by the gate and by `governance-data`, both always run.

---

## 9. ADD - missing requirements, protections, governance and validation

| # | Add | Missing | Proposed implementation | Effort |
|---|---|---|---|---|
| ADD-1 | **Done** - **Hook health check** `scripts/check_hooks.py` (developer safety); see Task 2 below | O4, O5, O6 are unmet: nothing reports missing, broken or wrongly installed hooks | Checks `core.hooksPath`, presence, executable bit, content hash vs. repository, stale copies in `.git/hooks`, Python/dependency availability (fallback mode), then a **self-test** pushing a contaminated ref to a temp remote that must be blocked. Called from `post-checkout`/`post-merge` (quick mode) and at onboarding. Optional `Governance-Hooks:` commit trailer reported by CI as information only, never gating | ~1 day |
| ADD-2 | **Central Audit Validation** step in the gate | Audit validation is a named central control in the requirements but today is implicit in the "Record gate decision" step | Separate `if: always()` step: verify every chain, require expected events, fail closed, publish the head digest in the job summary | ~2 h |
| ADD-3 | **Content-level check (G1)** | O1/O3 guarantee: content re-created under a new commit identity | Archive `test` tips before resets (`refs/archive/test/<date>`) as extra shared refs; hunk fingerprints of shared-only changes matched against approved features (`SHARED_CONTENT_IN_APPROVED`, warning first, blocking after a dry run over recent releases); optional Test-only marker files | 1-2 days |
| ADD-4 | **Release-record location** | Two RS branches with `release-data/` conflict on `stage`; resolving needs a forbidden merge | Recommended: records in the separate governance repository, checked out at a pinned commit by the workflows (governance-enhancements §15). Needs a client decision | 1-2 days |
| ADD-5 | **Authority guard test** | Nothing prevents a future edit from making a workflow depend on hooks or on PR-supplied tooling | Test fails if a workflow references `.githooks/` or `.git/release-governance/`, or a gating job runs scripts outside `.governance-tools` | ~2 h |
| ADD-6 | **Workflow validation** (`actionlint` in PR Validation) | Workflows are only YAML-parsed; expression and shell errors surface only on GitHub | `actionlint` job, required on `main` | ~1 h |
| ADD-7 | **Dependency automation** `.github/dependabot.yml` | Action and pip updates are manual; pinned SHAs go stale | Weekly updates for `github-actions` and `pip`, reviewed by CODEOWNERS | ~1 h |
| ADD-8 | **Rollback policy** | Re-deploying a previous Production SHA re-verifies its approvals; an expired approval blocks the rollback | `workflow_dispatch` input `rollback: true` that still blocks REVOKED and contaminated content but ignores expiry, with a mandatory change ticket and audit event | ~3 h |
| ADD-9 | **Approver identity check** | The registry names an approver; nothing proves that person approved the registry PR | Gate queries the PR reviews of the registry change (API) and requires the named approver among the approving reviewers | ~0.5 day |
| ADD-10 | **Audit anchoring** | A fully recomputed audit chain verifies (reproduced); integrity depends on the artifact store | Publish each run's chain head to the SIEM/archive at write time (or sign it), and verify new chains continue from the last anchored head | ~0.5 day + SIEM owner |

## 10. Objective coverage after this branch

| Objective | Today | After the ADD items |
|---|---|---|
| O1 Only approved features reach Production | ✅ except G1; depends on M1 | ✅ (ADD-3), proven in sandbox (M1) |
| O2 Failed-UAT features are blocked | ✅ | ✅ |
| O3 Reverse merges are detected | ✅ except G1 | ✅ (ADD-3) |
| O4 Missing hooks are detected | ✅ `check_hooks.py` (local) | ✅ |
| O5 Broken hooks are detected | ✅ checksum, corruption, executable, self-test | ✅ |
| O6 Incorrect hook installation is detected | ✅ path, disabled, symlink, stale copies | ✅ |
| O7 Fresh clones are supported | ✅ tested | ✅ |
| O8 Release managers can validate independently | ✅ | ✅ (+ADD-4 for the separate records repository) |
| O9 Audit evidence exists | ✅ with anchoring caveat | ✅ (ADD-2, ADD-10, online traceability) |
| O10 Governance works with or without hooks | ✅ tested | ✅ (+ADD-5 guard) |
| O11 Central validation is authoritative | ✅ by design for `stage`/`main`; PR checks into `test` use PR code; not yet run on GitHub | ✅ after trusted tooling in all gating jobs and M1 |

---

## Task 2 - Hook Reliability Framework (implemented)

Review of the installation process before this change: the only instruction was
`git config core.hooksPath .githooks`; nothing verified it, the hooks were committed non-executable (so git
ignored them on every clone), there was no version or checksum, and only the Python path wrote a local log.

| Requirement | Implementation | Test (`tests/test_hook_reliability.py`) |
|---|---|---|
| Hook exists | `HOOK_MISSING` | `test_hooks_path_to_another_directory_is_detected` |
| Hook executable | `HOOK_NOT_EXECUTABLE` | `test_non_executable_hook_is_detected` |
| Checksum matches expected version | sha256 vs. `.githooks/hooks.lock.json` from `origin/main` → `HOOK_MODIFIED` | `test_locally_modified_hook_fails_the_checksum` |
| Not corrupted | empty, no shebang, CRLF, `bash -n` → `HOOK_CORRUPTED` | `test_corrupted_hook_is_detected[crlf,truncated,empty]` |
| Version current | `release-governance-hook-version` header vs. lock → `HOOK_OUTDATED` | `test_outdated_hook_version_is_detected`, `test_stale_copied_hooks_are_detected` |
| Missing hooks | `HOOKS_NOT_INSTALLED` | `test_missing_installation_is_detected` |
| Disabled hooks | `HOOKS_DISABLED` (`""`, `/dev/null`, a file), `HOOK_DISABLED` (`*.disabled`, ...) | `test_disabled_hooks_path_is_detected`, `test_renamed_hook_is_reported_disabled` |
| Incorrect paths | `INCORRECT_HOOKS_PATH` (missing directory: error; other directory: warning + per-hook checks) | `test_hooks_path_to_missing_directory_is_detected`, `test_hooks_path_to_another_directory_is_detected` |
| Broken symlinks | `BROKEN_SYMLINK` (hooks directory or a hook) | `test_broken_symlink_hooks_directory_is_detected`, `test_broken_symlink_hook_is_detected` |
| Hooks really work | `--self-test`: installed hooks in a throw-away repo must block a contaminated push and pass a clean one | `test_self_test_*` (4 tests) |
| Hook audit record per execution | `.githooks/_hook_audit.sh`: EXIT trap, one JSON line with `timestamp, hook, result, user, git_branch` (+ `hook_version, mode, exit_code, details`) | `test_every_hook_execution_writes_an_audit_record`, `test_hook_still_works_when_the_audit_log_cannot_be_written`, `test_health_check_writes_its_own_audit_record` |
| Lock stays correct | `--verify-lock`; unit test in CI | `test_lock_matches_the_repository_hooks`, `test_stale_lock_is_detected` |
| Hooks stay developer safety controls | no workflow references hooks or hook data; `GitRepo` allows only reading `git config` | `test_no_workflow_depends_on_hooks`, `test_git_wrapper_allows_only_reading_config` |

Limits stated honestly: the health check runs where the developer runs it (onboarding, on request, release
manager asks for `--json`); a missing hook cannot report itself, and CI cannot see a workstation. The hook audit
log is local and editable, so it is feedback for the developer, never release evidence.

---

## Task 3 - Central Governance Layer (verified, two gaps fixed)

All controls run in GitHub Actions from trusted tooling and need no hooks
(`test_central_layer_runs_end_to_end_with_hooks_disabled` sets `core.hooksPath=/dev/null` and runs the CLIs as CI does).

| Requirement | Where | Status | Test (`tests/test_central_governance.py` unless noted) |
|---|---|---|---|
| Manifest: release ID | `release_id` (= branch, `RS-`/`RP-` pattern) | existed | `test_manifest_tracks_release_id_features_and_approval_metadata`, `test_release_without_release_id_or_feature_lists_is_rejected` |
| Manifest: approved features | `approved_features` (id, version, branch, commit, PRs, owner) | existed | same |
| Manifest: rejected features | `rejected_features` (id, version, branch, reason) | existed | same |
| Manifest: approval metadata | `approved_features[].approval` (`uat_entry_id`, `approved_by`, `approved_at`, evidence URIs) | **added** - checked against the registry (`APPROVAL_MISMATCH`), required by the gate (`--require-approval-metadata`) | `test_matching_approval_metadata_is_accepted`, `test_approval_metadata_that_differs_from_the_registry_blocks[*]`, `test_missing_approval_metadata_warns_and_is_required_by_the_gate`, `test_newer_revocation_makes_recorded_approval_metadata_stale` |
| Registry: feature, version, status, approver, date, evidence | `feature_id`, `version`, `status`, `approver{id,name,role}`, `timestamp`, `evidence[{type,uri,sha256}]` - all required | existed | `test_registry_entry_requires_each_tracked_field[*]`, `test_registry_rejects_an_unknown_status_and_a_passed_decision_without_evidence` |
| Engine: every released feature exists | `UNKNOWN_FEATURE`, `MISSING_APPROVED_FEATURE` (approved SHA not in release) | existed | `test_every_released_feature_exists`; `test_release_validator.py::test_missing_approved_feature_blocks` |
| Engine: every feature passed UAT | `FAILED_UAT`, `MISSING_UAT` (PENDING), expiry, `UNTESTED_APPROVAL` (never on Stage) | existed | `test_every_feature_passed_uat`; `test_client_process.py::test_production_requires_the_approved_commit_to_have_been_on_stage` |
| Engine: rejected features excluded | `REJECTED_CONTENT_INCLUDED`, `CONTAMINATED_APPROVAL`, patch-id | existed | `test_rejected_features_are_excluded` |
| Engine: no unidentified changes | `UNATTRIBUTED_COMMITS`, `MANUAL_MERGE_RESOLUTION`, `TEST_ARTIFACTS_INCLUDED` | existed (G1 open) | `test_no_unidentified_change_is_included` |

Gap also fixed: the schemas accepted only `feature/*` branches, so the documented `hotfix/<id>` path could not be
recorded (`test_hotfix_and_bugfix_branches_are_valid_feature_branches`).

---

## Task 4 - Reverse Merge Governance (implemented)

Before: detection blocked the merge and the release, but recorded only the merge commit - not **who** made it or
**when** - and a blocked release did not say whether a cleanup had been attempted or how to recover.

| Scenario | Implementation | Test (`tests/test_reverse_merge.py`) |
|---|---|---|
| 1 - Reverse merge detected: record when, who, branch, commit | `scripts/reverse_merge.py` builds an incident per `test`/`stage`/`RS-*` merge or squash: `merged_at`, `committed_at`, `detected_at`; `merged_by`, `committed_by`, `detected_by`; `branch`, `shared_branch`; `commit`, `shared_parent`, `subject`; `detection` source. Written to the report (`reverse_merges`), the step summary and a `REVERSE_MERGE_DETECTED` audit event | `test_scenario1_*` (3) |
| 2 - Hook missing: CI still detects | PR Validation runs the detector on a fresh clone; no hook involved | `test_scenario2_hook_missing_ci_still_detects` (developer hooks set to `/dev/null`, fresh CI clone) |
| 3 - Reverse merge exists, cleanup not completed: block release | Release check records the incident inside the approved feature with its cleanup status: `NOT_STARTED` (incl. files deleted by hand) or `REVERTED` (history still contaminated). Blocked by `TEST_MERGE_IN_APPROVED` / `CONTAMINATED_APPROVAL` | `test_scenario3_*` (4, incl. the completed rebuild that is approved) |
| 4 - Cleanup conflict: blocked, audit, recovery documented | A revert whose result does not restore the pre-merge files is `REVERTED_WITH_CONFLICT` (`paths_not_restored`). The `RELEASE_BLOCKED` audit event carries the incidents and `recovery` (RB-04); runbook RB-04 describes each status and the rebuild; the recovery is proven by a test | `test_scenario4_*` (3), `test_every_recovery_reference_exists_in_the_runbook` |

Also fixed while doing this: RB-03 told release managers to rebuild as `RP-2026-12-01-r2`, which fails the naming
rule (upper-case suffix) and `release_id == release_branch`; RB-02 sent the rebuilt feature from `test` straight to
UAT instead of through an `RS-*` Stage release.

Limits: `merged_by` is the commit identity (developer's git config), not an authenticated GitHub identity; the
GitHub audit log of the push is the authenticated record. Cleanup status is judged from history, so a revert
written as an ordinary commit with an edited message is reported as `NOT_STARTED` (still blocked - the safe side).

## Task 5 - Release Integrity Verification (implemented)

Design, pseudo logic and worked example: [release-integrity-verification.md](release-integrity-verification.md).

| Item | Class | Change |
|---|---|---|
| Commit-set algorithm in `verify_release_contents.py` (rules 1-9, `R == Allowed ∪ M ∪ G`) | KEEP | Already proved the equation; unchanged |
| Proof output: a boolean and two digests | MODIFY | Only re-checkable by re-running the same engine; now also a per-commit `certificate` with class, features, flags and `certificate_digest` |
| Independent verification | ADD | `scripts/verify_release_certificate.py`: re-checks coverage, each claim, rejected/test exclusion and freshness from git only, without the classification code; exit 0/1/2; audit event |
| Gate | ADD | Production gate step *Release integrity certificate* with `--expect-release-ref` |
| Tests | ADD | `tests/test_release_integrity.py` (15 cases, acceptance A15): correct release, contaminated release, direct commit, governance commit, tampered / forged / truncated / stale certificate, CLI end to end |

Limits: the re-check covers rules 1, 2, 3, 5 and 9 plus attribution; rules 4, 6, 7 and 8 and the UAT/manifest checks
need `validate_release.py`. The certificate digest is not a signature. G1 remains open. The gate step needs the script
on `main` first (trusted tooling comes from the PR base).

## Task 6 - Traceability Model (implemented)

Model, pseudo logic and reports: [traceability-model.md](traceability-model.md).

| Item | Class | Change |
|---|---|---|
| Per-feature chain in `build_traceability.py` (feature → PR → UAT → approver → deployment) | KEEP | Correct top-down view; unchanged in behaviour |
| Chain started from the approved feature, not from the production commit | MODIFY | A production commit outside every feature had no chain and was not reported. Every commit in `rev-list(production) − base` now gets a chain and a class; `UNTRACEABLE` blocks |
| Approver link was "id present" | MODIFY | `--approvers`: approver must be authorised for the feature (`authorised_approver`) |
| Manifest approval block not linked | MODIFY | `approval.uat_entry_id` must name the registry entry used (`uat_approval_matching_manifest`) |
| Base of the production change | ADD | `--base-ref` (gate passes the PR base; deploy gets it as a gate output); default first parent of the production merge |
| Reports | ADD | `--report-dir`: JSON, Markdown, CSV (formula and table injection neutralised); `--commit` lookup; `TRACEABILITY_COMMITS` audit event |
| Earlier finding "traceability lacks `--github-repository`" | CORRECTED | Not a defect: the option defaults to `GITHUB_REPOSITORY`, which Actions sets, and `GITHUB_TOKEN` is passed, so CI runs online. Still unverified on GHES (M1) |

## Task 7 - Multi-Repository Support (implemented)

Inventory, design and clone check: [multi-repository-support.md](multi-repository-support.md).

| Item | Class | Change |
|---|---|---|
| `ref_candidates` / `resolve`: local branch as a fallback for short names | MODIFY | **Defect found:** `--release-ref RP-…` validated the *local* branch (an unpushed hotpatch passed in one clone), and an unpushed local `RS-*` counted as Stage deployment. With an `origin` remote, short names now resolve to `origin/<name>` only |
| Feature-tip discovery (`check_feature_records`, `detect_test_merge`) read local `feature/*` | MODIFY | `origin/feature/*` only in clones with a remote |
| Manual audit events appended to a local, git-ignored file (runbook RB-03, RB-04) | MODIFY | *Governance Record* workflow; local `--append` refused outside CI (`--local-draft` for marked drafts) |
| No way to tell whether a clone matches the server | ADD | `scripts/check_clone_state.py` (stale/pruned/unfetched refs, local governance data, local audit events, shallow, digest) |
| Hook audit and `core.hooksPath` local | KEEP | Developer safety by design; authoritative events are central |
| Tests | ADD | `tests/test_multi_clone.py` (12): four clones with real local noise, same verdict; each local-only data class |

## Task 8 - Failure Mode Analysis (implemented)

Analysis (Failure / Detection / Prevention / Recovery for all 12 modes, residual risk, evidence):
[failure-analysis.md](failure-analysis.md#task-8---failure-mode-analysis).

| Item | Class | Change |
|---|---|---|
| Rebase of a feature that had merged `test` | ADD (defect) | **Reproduced:** the copies of another team's commits had new SHAs, no merge and no message, so the release was APPROVED. Rule 10 `FOREIGN_CHANGE_COPIED` (patch-id + owner named by the merge into test) blocks it, also after the other branch was deleted; an owner's own rebase is not flagged |
| `check_hooks.py --verify-lock` documented as a CI check but run by no workflow | MODIFY | Added to PR Validation |
| Force push, rebase, missing data at the CLI had no dedicated tests | ADD | `tests/test_failure_modes.py` (9 cases), acceptance A18 |
| Failure matrix row "Missing hooks: n/a" | MODIFY | Detected by `check_hooks.py`; no Production impact |

## Task 9 - Security Review (implemented)

Inventory, tampering analysis and remaining risks: [security-review.md §5](security-review.md#5-task-9---unsafe-commands-and-local-metadata-tampering).

| Item | Class | Change |
|---|---|---|
| `reset --hard`, `clean -fd`, `push --force` | KEEP (already replaced) | Not recommended anywhere; a repository scan test keeps it so |
| `reset --keep ORIG_HEAD` in hooks, detector, runbook | MODIFY | `ORIG_HEAD` moves with pull/rebase/reset; replaced by the exact `<merge-sha>^1` (post-merge prints it) |
| `git restore` / `git checkout --` without a copy | MODIFY | `git stash push -- <path>` first |
| Restoring a force-pushed shared branch "from the reflog" | MODIFY | No second force push: `restore/<b>` branch + reviewed admin bypass, recorded centrally |
| `git replace` / grafts / `GIT_*` env change the history the tools see | ADD (defect) | **Reproduced:** four contamination findings vanished in a tampered clone. `GitRepo` now ignores them; same verdict (tested) |
| Clone check trusted `origin` | ADD | `--expected-origin` → `ORIGIN_UNEXPECTED`; credentials in URLs masked |
| Writing git commands through the wrapper | KEEP | Refusal now tested for `replace`, `update-ref`, `gc`, `reflog expire`, `config` writes |

