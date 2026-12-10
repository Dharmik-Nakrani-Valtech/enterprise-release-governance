# Demo Guide: How to Present Release Governance

A live demo of about 25 minutes on a laptop. It needs no GitHub access: the script builds a throw-away copy of the
client process locally, with a local bare repository standing in for GitHub. Pair it with the slides in
`docs/Release-Governance-Overview.pptx` and the plain-language summary in [how-it-works.md](how-it-works.md).

## 1. Before the demo (10 minutes, the day before)

Requirements: git, Python 3.9 or newer, a terminal with a large font.

```bash
cd enterprise-release-governance
python3 -m venv ../demo-venv && source ../demo-venv/bin/activate
pip install -r requirements.txt
python demo/setup_demo.py --path ../governance-demo     # builds the demo; refuses to overwrite an existing folder
cd ../governance-demo/app
```

Define this shortcut in the same terminal. It runs the release check against the Production manifest:

```bash
V() { python scripts/validate_release.py --verify-git --repo . --base-ref main \
      --approvers ../data/uat-approvers.json --manifest ../data/release-manifest.yaml \
      --registry ../data/uat-registry.json --require-registry-pin --require-approval-metadata \
      --expected-target production "$@"; }
```

Do a full dry run once, then build a **fresh** demo folder for the real session
(`python demo/setup_demo.py --path ../governance-demo-2`): Act 5 changes the demo branch.

## 2. The story you are telling

Four teams share `test`. The UAT results on Stage were:

| Feature | Team | UAT result |
|---|---|---|
| PAYMENT 2.3.0 | A | PASSED |
| CUSTOMER 1.8.0 | A | PASSED |
| REPORTING 1.1.0 | A | **FAILED** (export totals incorrect) |
| INVENTORY 0.9.0 | B | PENDING |

The PAYMENT developer then accidentally merged `test` into `feature/payment`. That branch now carries REPORTING,
INVENTORY and a temporary debug commit. **The question for the audience: can that reach Production?**

## 3. The demo, act by act

### Act 1: The shared test branch (2 min)

```bash
git log --oneline --graph test | head -15
```
Shows: the four features merged into `test`, plus `temp: enable debug logging for UAT`.
Say: "This is normal. QA needs everything together. The danger is when it flows back."

### Act 2: The accident (3 min)

```bash
git log --oneline -4 feature/payment
python scripts/detect_test_merge.py --base main --head refs/heads/feature/payment --head-branch feature/payment
```
Expected result: exit 1, with these findings:
```
[ERROR] TEST_MERGE_DETECTED: 'test' was merged into feature/payment (merge 723f9dac9e29, ...)
[ERROR] TEST_ARTIFACTS_PRESENT: 4 merge commit(s) that exist only on 'test' are in the branch
[ERROR] TEST_ONLY_COMMITS: 1 commit(s) made directly on 'test' (temporary test code) are in the branch
```
Say: "One command, one mistake: the branch now holds another team's code, a failed feature and debug code."

Commit IDs differ on each build. Use the full name `refs/heads/feature/payment`: the short name means the
central (pushed) copy, which is still clean in the demo.

### Act 3: The developer's early warning (4 min)

```bash
python scripts/check_hooks.py                    # HOOKS_NOT_INSTALLED: a fresh clone has no hooks
git config core.hooksPath .githooks
python scripts/check_hooks.py --self-test        # HEALTHY: proves the hook really blocks
git switch feature/payment
git push origin feature/payment
```
Expected result: `*** PUSH BLOCKED by release-governance pre-push hook ***`, the same three findings and the
exact, safe recovery commands.
Say: "That is the safety net on the laptop. It is optional, and a developer can skip it. So it is not what protects
Production. Watch what happens next."

### Act 4: The Production release check (6 min). The key moment

The correct release, built from the approved commits:
```bash
V --release-ref RP01122026 --output ../audit/release-good.json --audit-file ../audit/demo.jsonl
```
Expected result: `Release RP01122026: APPROVED`, exit 0. INVENTORY is excluded because its UAT is pending.

The same release built from the contaminated branch:
```bash
V --release-ref RP01122026-BAD --output ../audit/release-bad.json --audit-file ../audit/demo.jsonl
python ../tools/explain_report.py ../audit/release-bad.json
```
Expected result: `BLOCKED (4 errors)`. The plain-language explanation lists, by commit:
- REPORTING and INVENTORY code ("a feature that is NOT approved");
- the `test`-only merges and the debug commit;
- the commits no UAT approval covers.

Say: "This runs in GitHub Actions as a required check. The hook was skipped or never installed? It doesn't matter.
The release still cannot merge."

Optional proof: `git config core.hooksPath /nonexistent`, then run the BAD command again. It is still blocked.

### Act 5: Safe recovery (3 min)

```bash
git switch feature/payment
git branch backup/feature-payment-before-cleanup           # keeps every commit
M=$(git log --merges --format=%H -1 --grep="Merge branch 'test'")
git reset --keep "$M^1"                                     # back to just before the merge; refuses to lose local work
git cherry-pick backup/feature-payment-before-cleanup      # re-apply the developer's own later commit
python scripts/detect_test_merge.py --base main --head refs/heads/feature/payment --head-branch feature/payment
git push origin feature/payment
```
Expected result: no findings (exit 0) and the push goes through.
Say: "No force push and no lost work. The backup branch keeps everything."

### Act 6: Traceability, from a Production commit to an approver (3 min)

```bash
python scripts/build_traceability.py --repo . --manifest ../data/release-manifest.yaml \
  --registry ../data/uat-registry.json --approvers ../data/uat-approvers.json \
  --production-ref production-sim --release-ref RP01122026 --offline --pre-deployment \
  --report-dir ../audit/traceability
open ../audit/traceability/traceability.md        # or show traceability-commits.csv in Excel
```
Expected result: `Traceability RP01122026: COMPLETE`. Every Production commit is listed with its
release, feature, PR, UAT entry and approver, and 0 are untraceable.
Say: "This is the answer to the auditor's question: who approved what is running?"

### Act 7: Tamper-evident audit (2 min)

```bash
python scripts/create_audit_report.py --input ../audit/demo.jsonl --output ../audit/audit-report.json --require-events
python ../tools/tamper_audit.py ../audit/demo.jsonl          # edits one record in a COPY
python scripts/create_audit_report.py --input ../audit/tampered/demo.jsonl --output ../audit/tampered.json --require-events
```
Expected result: first `"integrity_ok": true`, then `"integrity_ok": false` with exit 3.
Say: "Every record is chained to the one before it. Change one, and the chain breaks."

### Close (2 min)

Back to the slides: what each role does, the known limits, and the next step (a sandbox run on the client's GitHub
Enterprise Server).

## 4. Likely questions

| Question | Answer |
|---|---|
| "What if a developer skips the hook?" | Act 4: the central check blocks the release anyway. Hooks are only an early warning |
| "What if they squash or cherry-pick test code?" | Blocked: the check compares commit contents (patch-id) and the default squash message. A hand-edited squash message is the one known gap; PR review and UAT on the exact commit cover it for now |
| "Can someone edit the UAT approvals?" | The registry only accepts new decisions, from named approvers, through reviewed PRs. Editing history is rejected (`HISTORY: entry ... was modified`) |
| "Does it slow releases down?" | The checks run automatically on the PR. The release manager's extra work is the manifest. Measuring the real effort is part of the pilot |
| "Has it run on our GitHub?" | Not yet. That is Phase 0 of the [migration plan](migration-plan.md) |

## 5. If something goes wrong

| Symptom | Fix |
|---|---|
| `Refusing to overwrite existing folder` | Use a new `--path`, for example `../governance-demo-3` |
| Act 2 shows `findings: 0` | You used `feature/payment` instead of `refs/heads/feature/payment`, or Act 5 already ran. Build a fresh demo folder |
| `V: command not found` | Define the shortcut again in this terminal (section 1) |
| `No module named yaml` | Activate the venv: `source ../demo-venv/bin/activate` |

When finished, delete the demo folder. It contains only demo data.
