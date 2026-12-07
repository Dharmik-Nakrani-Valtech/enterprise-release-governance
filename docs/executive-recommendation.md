# Executive Recommendation: Hook-only, Centralized or Hybrid

**Recommendation: the hybrid approach.** Centralized validation in GitHub Actions is the only control that
decides what reaches Stage and Production. Git hooks stay as an optional developer safety net that warns
early. Hooks carry no governance weight.

This is not a vote for "a bit of both". The two layers have different jobs. **Only the central layer is
trusted.** Hooks shorten the time between a mistake and its discovery. Every guarantee below holds with no hooks
installed.

Evidence: branch `governance-hardening`, 247 automated tests (245 pass, 2 expected failures for known gap G1),
acceptance A1–A19 passing. Not yet run on the client GitHub Enterprise Server (M1). Details are in
[final-proposal.md](final-proposal.md).

## 1. The options

| | Hook-only | Centralized only | **Hybrid (recommended)** |
|---|---|---|---|
| Where the decision is made | Each developer's machine | GitHub Actions required checks, from a fresh clone | GitHub Actions required checks |
| Role of hooks | The control | None | Early warning only, never evidence |
| Can a developer skip it? | Yes | No (ruleset + required check) | Central: no. Hooks: yes, by design |
| When the mistake is found | At merge or push, if hooks run | At PR or release validation | At merge/push (hook) **and** at PR/release (central) |

## 2. Evaluation against the review concerns

| Review concern | Hook-only | Centralized only | Hybrid | Evidence |
|---|---|---|---|---|
| Accidental `test → feature/*` never silently reaches Production | **Fails**: skipped with `--no-verify`, not installed, or merge made in the GitHub UI, where client hooks never run | Meets | Meets | A4: with hooks removed, CI still blocks (`test_scenario_d_hooks_removed_ci_still_blocks`) |
| Fresh clone and several clones give the same verdict | **Fails**: a fresh clone has no hooks (`core.hooksPath` unset), and each clone judges its own local branches | Meets: short branch names resolve only to `origin/*` | Meets | A5, A17. Reproduced defect: an unpushed local `RP-*` branch passed in one clone before the central ref policy |
| Squash, cherry-pick and rebase copies of test content | Partial: a local hook sees only the local branch, not who owns a copied commit | Meets (rule 10, patch-id checks) | Meets | A11, A15. Reproduced defect: `git merge test` then `git rebase main` shipped another team's code as APPROVED, now blocked by `FOREIGN_CHANGE_COPIED` |
| Force push, cleanup conflicts, recovery | **Fails**: cannot stop a force push from another clone | Meets: rulesets forbid force push; recovery never rewrites history | Meets; the hook also prints the exact safe recovery command at merge time | A18; [operations-runbook.md](operations-runbook.md) |
| Tampered local data (replace refs, grafts, env redirection, edited hooks) | **Fails**: the attacker controls the machine the hook runs on | Meets: fresh CI clone, git hardening | Meets | A19. Reproduced defect: a local `git replace` ref hid a test merge and removed 4 findings, now neutralized |
| Traceability: Production commit → release → feature → PR → UAT approval → approver | **Fails**: no central data | Meets | Meets | A16; reports in JSON, Markdown and CSV |
| Audit evidence is complete and tamper-evident | **Fails**: hook logs are local and forgeable | Meets: hash-chained events, fail closed, published on every run | Meets | A7, A17; [audit-framework.md](audit-framework.md) |
| Hook reliability (missing, disabled, outdated, corrupted) | Critical: every failure is a governance failure | Not applicable | Low impact: a broken hook costs early warning, never safety. `check_hooks.py` detects all states; CI verifies the hook lock | A12 |
| Developer experience: find mistakes before they spread | Good, when installed | **Weaker**: found only after the push, when the contamination is already on the remote branch and others may have built on it | Best: `post-merge` warns at once, `pre-push` stops it leaving the machine, CI catches the rest | A12, A14 |
| Operational simplicity | Simple to start, impossible to assure | One place to operate | One place to operate; hooks are opt-in, with one setup command and a self-test | [hook-framework.md](hook-framework.md) |

**Hook-only is not viable.** It fails six of the ten concerns. Under hook-only, Production integrity depends on every
developer having working hooks and never skipping them. The organization cannot verify that, and GitHub UI merges
bypass it completely.

**Centralized only is sufficient for integrity.** It meets every governance concern. Its one weakness is
timing: a developer learns about a `git merge test` only after pushing it. By then the shared feature branch is
contaminated, and recovery involves the other people who pulled it.

**Hybrid keeps the centralized guarantees and adds early feedback.** The only additional cost is the hook
files, `check_hooks.py` and one lock check in PR Validation, all of which are already built and tested. Because
no workflow reads hook output (enforced by a test), hooks cannot weaken the central decision. A hook that is
missing, outdated or deliberately skipped changes nothing about what reaches Production.

## 3. Why hybrid best addresses the main problem

The main problem was that an accidental `test → feature/*` merge must never silently reach Production.
Hybrid stops it at four independent points. The first two are optional. **Any one of the last two is enough on
its own:**

1. `post-merge` hook: warns immediately and gives the exact reset command (`git reset --keep <merge-sha>^1`).
2. `pre-push` hook: blocks the push.
3. PR Validation (required): blocks the PR and records `REVERSE_MERGE_DETECTED`.
4. Release Validation and Production Gate (required): commit-level proof that the release equals approved
   feature versions minus rejected features minus foreign test artifacts, plus an independent certificate
   re-check.

## 4. What the recommendation does not solve (stated plainly)

| Item | Impact | Mitigation until closed |
|---|---|---|
| G1: test content imported with an **edited** squash message | Not detected by any option, hooks included | PR review and UAT on the exact commit; content-level check proposed |
| M1: not yet run on the client GHES | Rulesets and environments unproven on the target server | Phase 0 sandbox before rollout ([migration-plan.md](migration-plan.md)) |
| Admin bypass of rulesets | The central control is only as strong as its bypass list | Empty bypass lists, `enforce_admins`, monthly review |
| Approver identity asserted in data; audit chain not anchored externally (T12); Actions not SHA-pinned (T13) | Residual trust in repository data and supply chain | Open items in [final-proposal.md §9](final-proposal.md#9-limitations-and-open-decisions) |

## 5. Decision requested

Adopt the hybrid model:

- Central validation is the only production control, made required in the order of
  [migration-plan.md](migration-plan.md).
- Hooks are recommended for every developer but not mandated. Never use hook data as evidence.
