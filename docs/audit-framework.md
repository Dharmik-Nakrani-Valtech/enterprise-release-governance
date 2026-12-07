# Audit Framework

Every governance decision produces evidence that is central, tamper-evident and complete, or the decision
fails. Implementation:
- [scripts/governance_common.py](../scripts/governance_common.py): `AuditLogger`, `verify_chain`;
- [scripts/create_audit_report.py](../scripts/create_audit_report.py): consolidation and manual events;
- [.github/workflows/audit-publish.yml](../.github/workflows/audit-publish.yml);
- [.github/workflows/governance-record.yml](../.github/workflows/governance-record.yml).

## 1. Evidence layers

| Layer | Written by | Where | Authority |
|---|---|---|---|
| Audit events (JSON Lines, hash-chained) | every validator in CI (`--audit-file … --audit-required`) | `audit/out/*.jsonl` in the run's artifact | **Authoritative** |
| Reports | validators (`--output`), traceability (`--report-dir`), release certificate | same artifact | Authoritative copy of the decision |
| Consolidated audit report | Audit Publish, after every governance workflow (success **or** failure) | `audit-report-<run>` artifact, 400 days | Authoritative, integrity-verified |
| Manual governance decisions | Governance Record workflow (authenticated `GITHUB_ACTOR`, `governance-records` environment) | its artifact, consolidated by Audit Publish | Authoritative |
| Hook audit records | developer hooks, `check_hooks.py` | `.git/release-governance/hook-audit.jsonl` (local) | **Never evidence**: developer safety only |
| Local drafts | `create_audit_report.py --append … --local-draft` | local file, `details.local_draft: true` | Not evidence. Without `--local-draft`, local appends are refused |

## 2. Event format

```json
{"sequence": 7, "timestamp": "2026-12-01T10:15:02Z", "user": "<GITHUB_ACTOR>", "source": "validate_release",
 "action": "RELEASE_CONTENT_VERIFICATION", "result": "PASSED", "release": "RP-2026-12-01",
 "feature": null, "version": null, "approval": null,
 "details": {"proof": {...}, "certificate_counts": {...}}, "context": {"executor": "github-actions", "run_id": "...", "sha": "...", "ref": "...", "workflow": "..."},
 "prev_hash": "<hash of event 6>", "hash": "sha256(prev_hash + canonical(event))"}
```

Actions in use:

| Area | Actions |
|---|---|
| Data | `MANIFEST_VALIDATION`, `UAT_REGISTRY_VALIDATION`, `FEATURE_RECORD_CHECK` |
| Release | `RELEASE_VALIDATION_STARTED`, `FEATURE_DECISION`, `RELEASE_CONTENT_VERIFICATION`, `RELEASE_CERTIFICATE_VERIFICATION`, `RELEASE_APPROVED` / `RELEASE_BLOCKED` (with `recovery` and reverse-merge incidents) |
| Reverse merges | `TEST_MERGE_DETECTION`, `REVERSE_MERGE_DETECTED` (when, who, branch, commit, cleanup status) |
| Traceability | `TRACEABILITY_CHAIN` (per feature), `TRACEABILITY_COMMITS` (per production change) |
| Gate and deploy | `PRODUCTION_GATE`, `PRODUCTION_DEPLOYMENT` |
| Manual | `RECOVERY_COMPLETED`, `RECOVERY_APPROVED`, `RELEASE_REBUILT`, `INCIDENT_NOTE`, `EXCEPTION_APPROVED` (Governance Record only) |
| Completeness | `AUDIT_GAP`: a governance run produced no events |

Hook audit record (local, separate format): `timestamp`, `hook`, `result` (PASSED / BLOCKED / WARNING / SKIPPED /
ERROR), `user`, `git_branch`, `hook_version`, `mode`, `exit_code`, `details`.

## 3. Guarantees

| Guarantee | Mechanism | Tested |
|---|---|---|
| Fail closed | `--audit-required`: an event that cannot be written stops the run (exit 3) | A7 |
| Tamper evidence | each event hashes the previous one. An edited, deleted or reordered line breaks the chain; `create_audit_report.py` reports `integrity_ok: false` (exit 3) | A7, `demo/tamper_audit.py` |
| Durable writes | each line is written with `fsync`, and reports are replaced atomically; a crash leaves at most a truncated last line, which is reported | A7 |
| Completeness | Audit Publish runs after every governance workflow, including failed ones; no events → `AUDIT_GAP` | workflow |
| Authenticated actor | CI events use `GITHUB_ACTOR`; manual decisions only through the Governance Record workflow | A17 |
| No local-only evidence | local `--append` refused outside CI; clone check reports `LOCAL_AUDIT_EVENT` | A17 |
| No secrets | the token is read from the environment and never logged; credentials in remote URLs are masked | A19 |

## 4. Operating it

```bash
# consolidate and verify (what Audit Publish does)
python scripts/create_audit_report.py --input audit/out --output audit/out/audit-report.json --require-events
# record a manual decision (never a local file)
gh workflow run governance-record.yml --ref main -f action=RECOVERY_COMPLETED -f release_id=RP-2026-12-01 \
   -f details='{"incident":"<sha>","rebuilt":"<sha>"}'
# fetch a run's evidence for an auditor
gh run download <run-id> -n audit-report-<run-id>
```

Retention: 400 days in GitHub artifacts. Forward to the long-term archive or SIEM (RB-08).

## 5. Limits

- **T12:** a hash chain recomputed from scratch still verifies. Its integrity rests on the artifact store and
  the SIEM copy. Proposed: anchor the chain head outside the repository (signing or SIEM at write time;
  artifact attestations depend on GHES support, M1).
- `user` in hook records and commit authors come from local git config and are not authenticated.
