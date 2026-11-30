# Failure Analysis

Uniform exit codes: `0` pass · `1` validation failed (release blocked) · `2` data/infrastructure error
(blocked) · `3` audit failure (blocked, fail closed). Every non-zero exit fails the required check.

## Failure mode matrix

| Failure | Detection point | Error code(s) | Behaviour | Recovery |
|---|---|---|---|---|
| Missing hooks | n/a - hooks are optional | - | No impact; CI enforces everything | RB-07 |
| Hooks bypassed (`--no-verify`) | Server-side workflows | `TEST_MERGE_DETECTED`, `FORBIDDEN_BRANCH_FLOW` | PR check fails; release proof blocks | RB-02 |
| Invalid manifest (schema) | `validate_manifest.py` | `SCHEMA: <path>: <msg>` | Blocked, exit 1 | Fix via PR |
| Corrupt manifest (YAML syntax, empty, duplicate keys) | loader | `LOAD:`, `duplicate key` | Blocked, exit 2 | RB-06 |
| Unquoted version (`2.3` → float) | schema | `SCHEMA: .../version` | Blocked | Quote values |
| Invalid / corrupt registry | `validate_uat_registry.py` | `SCHEMA:`, `LOAD:` | Blocked | RB-06 |
| Registry history rewritten | append-only check | `HISTORY:` | Blocked | Restore entry, append new |
| Self-approval | SoD | `SEGREGATION:` | Blocked | Different approver |
| Failed UAT included | cross-validation | `FAILED_UAT` | Blocked | Remove from manifest |
| Missing UAT | cross-validation | `MISSING_UAT` | Blocked | Complete UAT |
| Unknown feature | cross-validation / proof | `UNKNOWN_FEATURE`, `UNATTRIBUTED_COMMITS` | Blocked | Register or remove |
| Expired / revoked approval | cross-validation | `EXPIRED_UAT`, `FAILED_UAT` | Blocked | Re-UAT |
| Rejected feature content in release | proof | `REJECTED_CONTENT_INCLUDED` | Blocked | RB-03 |
| Foreign test commits | proof | `TEST_ARTIFACTS_INCLUDED`, `TEST_ONLY_COMMITS` | Blocked | RB-03 |
| Approved SHA itself contaminated | proof | `CONTAMINATED_APPROVAL`, `TEST_MERGE_IN_APPROVED` | Blocked | RB-04 |
| Cherry-picked rejected change | patch-id | `CHERRY_PICKED_FORBIDDEN_CHANGE` | Blocked | RB-05 |
| Approved feature missing from release | proof | `MISSING_APPROVED_FEATURE` | Blocked | Merge approved SHA |
| Conflicting data (manifest vs registry SHA/branch, approved+rejected, same-time PASSED/FAILED, one version → two SHAs) | validators | `CONFLICT:` | Blocked; ambiguous registry decisions resolve to most restrictive status | RB-06 |
| Registry pin mismatch | `uat_registry_sha256` | `INTEGRITY:` | Blocked | Re-pin after review |
| Manual/evil merge resolution | proof | `MANUAL_MERGE_RESOLUTION` | Warning (error if `strict_merges`) | Resolve in feature branch |
| Shallow clone / missing refs | `GitRepo` | `REPOSITORY:`, `REF:` | Blocked (fail closed) | RB-10 |
| Git not available / repo not found | engine | `GIT:` | Blocked, exit 2 | Fix runner |
| Audit write failure | `AuditLogger(required=True)` | `AUDIT FAILURE` | Blocked, exit 3 | RB-08 |
| Audit tampering | `verify_chain` | `AUDIT INTEGRITY` | `integrity_ok: false`, exit 3 | RB-08 |
| Partial execution (job killed, runner lost) | `audit-publish`, `--require-events`, atomic report writes | `AUDIT_GAP` | Gate never reported success → merge/deploy impossible | Re-run workflow |
| Traceability gap | `build_traceability.py` | `TRACEABILITY:` | Blocked | Add PR/approval/deployment link |
| GitHub API unavailable | traceability (online) | `GitHub API lookup failed` | Blocked (fail closed) | Re-run; offline mode is for local use only |

## Partial execution guarantees
- Required status checks report success only when a job *completes* successfully. A cancelled, timed-out or
  crashed job leaves the check failed/pending, so a merge cannot happen.
- `production-gate` uses `cancel-in-progress: false`; the deploy job `needs: gate`.
- Reports are written atomically (`tmp` + `os.replace`); audit events are `fsync`ed line by line, so a crash
  leaves at worst a truncated final line, which `create_audit_report.py` reports as a possible partial write.

## Conflict resolution rules
1. Most restrictive wins on equal timestamps (`REVOKED` > `FAILED` > `PENDING` > `PASSED`).
2. The latest decision per `(feature, version)` is effective; a later `REVOKED` beats an earlier `PASSED`.
3. A version maps to exactly one SHA and one branch; otherwise `CONFLICT`.
4. Manifest SHAs, if given, must equal the registry SHA; the registry is authoritative.
5. A feature whose latest registry status is `FAILED`/`REVOKED` is forbidden even if omitted from
   `rejected_features` (`AUTO_REJECTED`).
