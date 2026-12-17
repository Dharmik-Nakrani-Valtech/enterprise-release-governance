# Multi-Repository Support

> Developer clone A, developer clone B, the release manager's clone and a fresh clone reach the same verdict.
> **No critical metadata exists only locally.**

Implementation:
- [scripts/governance_common.py](../scripts/governance_common.py): the central ref policy;
- [scripts/check_clone_state.py](../scripts/check_clone_state.py): the clone consistency check;
- [.github/workflows/governance-record.yml](../.github/workflows/governance-record.yml): central manual records;
- [scripts/create_audit_report.py](../scripts/create_audit_report.py): local appends refused.

Tests: [tests/test_multi_clone.py](../tests/test_multi_clone.py) (acceptance A17). They use one central bare repository
and four clones with realistic local state.

## 1. Inventory of local-only data

Everything the tooling reads or writes that a clone may hold without the server having it:

| # | Data | Where it lived | Critical? | Before | Now |
|---|---|---|---|---|---|
| L1 | **Short branch names** (`test`, `stage`, `RS[0-9]*`, `RP[0-9]*`, `feature/*`) given to the tools | local `refs/heads/*` could win: `--release-ref RP…` used the **local** branch (incl. unpushed commits); `RS[0-9]*` patterns matched local branches | **Yes**: an unpushed local `RS[0-9]*` branch counted as a Stage deployment (UAT evidence); a local RP with a hotpatch was validated instead of the central one | **Moved**: with an `origin` remote, a short name resolves to `origin/<name>` only; a local-only branch does not resolve; patterns and feature-tip discovery read `refs/remotes/origin/*` only. `refs/heads/<name>` or a SHA still selects local state explicitly |
| L2 | **Manual governance events**: `RELEASE_REBUILT`, `RECOVERY_COMPLETED`, approvals of exceptions | `audit/out/manual.jsonl` in the release manager's clone (git-ignored) | **Yes**: a recovery decision that no other clone, CI run or auditor could see | **Moved**: *Governance Record* workflow (`workflow_dispatch` from the default branch, `governance-records` environment, authenticated `GITHUB_ACTOR`, hash-chained audit artifact, consolidated by *Audit Publish*, 400 days). Local `--append` is refused outside CI; `--local-draft` writes a draft marked `local_draft: true`, never evidence |
| L3 | **Governance data edits**: manifest, UAT registry, approvers, hook lock | working tree / unpushed commits | **Yes**: the clone's verdict depends on a decision that is not central | **Detected**: `LOCAL_GOVERNANCE_DATA` when the file matches neither `origin/main` nor the pushed current branch. The central copy is the one on the server (CI reads its checkout; the gate reads trusted data from the PR base). The fix is a PR |
| L4 | **Stale remote-tracking refs**: missed pushes, deleted branches still present, branches never fetched | `refs/remotes/origin/*` of an old clone | **Yes**: a deleted `RS[0-9]*` still counted; a moved `test` changed T | **Detected**: `STALE_REF`, `PRUNABLE_REF`, `REF_NOT_FETCHED` (via `git ls-remote origin`); `central_state_digest` compares clones; `REMOTE_UNREACHABLE` fails closed |
| L5 | **Shallow history** | `--depth` clones | **Yes**: proofs need full history | Already fail-closed (`REPOSITORY: shallow clone`); now also `CLONE_SHALLOW` |
| L6 | **Hook audit records** | `.git/release-governance/hook-audit.jsonl`, `audit.jsonl` | No: developer safety, forgeable, may hold personal data | **Kept local by design** (`LOCAL_HOOK_AUDIT` info). The authoritative record of the same event is central: PR Validation's `REVERSE_MERGE_DETECTED` audit event |
| L7 | **Hook installation** (`core.hooksPath`) | `.git/config` | No: no workflow depends on hooks | Kept local; expected versions are central (`.githooks/hooks.lock.json`, read from `origin/main` first) |
| L8 | **Local reports** (`--output`, `--report-dir`) of a release manager run | `audit/out/` | No: a copy | The authoritative reports are the CI artifacts. To re-check locally, download them (`gh run download`) and run `verify_release_certificate.py` |
| L9 | **Commit author identity** (`user.name` / `user.email`) | local git config | Partly: "who" in incidents and traceability | Unchanged and labelled as non-authenticated; the authenticated record is the GitHub audit log of the push (open item) |
| L10 | **Acceptance evidence, demo sandboxes** | `acceptance-evidence/`, `/tmp` | No | Attach to the review; not governance data |

Already central and unchanged: the manifest on the release branch, the UAT registry and approvers on `main` (with
the registry pin), the workflows and trusted tooling (from the PR base), the CI audit artifacts and the
consolidated reports.

## 2. Ref policy (design)

```text
resolve(name):
    if the clone has an origin remote and name is a short branch name:
        if origin/<name> exists:      use origin/<name>       # the same in every clone
        elif a local <name> exists:   unresolved              # local-only: never evidence
    else: git rev-parse as usual                              # SHA, refs/..., origin/..., HEAD, tags, a~1
patterns (RS[0-9]*):     refs/remotes/origin/* only
feature tips:        refs/remotes/origin/feature/* only
no origin remote:    local fallback (local sandbox, unit tests)
```

So a verdict can differ between clones in only three ways. Each is now reported:
- the clone is stale (L4);
- governance data exists only locally (L3);
- the clone is shallow (L5).

## 3. Clone check

```bash
python scripts/check_clone_state.py --repo .    # exit 0 CONSISTENT, 1 INCONSISTENT, 2 usage/infra
```

| Clone | Typical findings | Verdict risk |
|---|---|---|
| Developer A, with a never-pushed `RS01012099` and a local `test` | `LOCAL_ONLY_BRANCH`, `LOCAL_BRANCH_DIVERGES` (warnings) | none: ignored by the tools |
| Developer B, after missing a colleague's push | `STALE_REF`, `REF_NOT_FETCHED`, `PRUNABLE_REF` | yes, until `git fetch --prune` |
| Release manager, with an edited registry or a local recovery note | `LOCAL_GOVERNANCE_DATA`, `LOCAL_AUDIT_EVENT` | yes: open a PR, or use the Governance Record workflow |
| Fresh clone | none; `central_state_digest == remote_state_digest` | none |

`ls-remote` needs read access to the server. In CI the check is not needed: the runner makes a fresh,
full clone every time.

## 4. Limits

- Governance data is compared by git blob id. A `.gitattributes` line-ending conversion could make an
  unchanged file look edited (a false positive, the safe side).
- The *Governance Record* workflow and its `governance-records` environment reviewers have not been run
  on the client GHES (M1).
- A workflow dispatched from a branch other than the default is refused. A branch that edits the
  workflow itself can remove that check. Mitigation: the record carries `source_run`, `GITHUB_REF` is
  in the run context, and reviewers on the environment.
- The authenticated identity of commit authors is still open (L9).
