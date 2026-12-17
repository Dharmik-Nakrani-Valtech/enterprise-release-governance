# Hook Health and Validation Framework

Hooks are **developer safety controls**. They warn early, on the developer's machine. They are never production
governance: no workflow depends on them (tested), and every guarantee holds with no hooks installed (A4, A13).
Diagram: [diagrams/hook-framework.mmd](../diagrams/hook-framework.mmd).

| Part | File |
|---|---|
| Hooks | [.githooks/pre-push](../.githooks/pre-push), [.githooks/post-merge](../.githooks/post-merge) (version header `release-governance-hook-version: 4`) |
| Audit helper | [.githooks/_hook_audit.sh](../.githooks/_hook_audit.sh) (sourced, not executable) |
| Expected state | [.githooks/hooks.lock.json](../.githooks/hooks.lock.json): version and sha256 per file |
| Health and validation | [scripts/check_hooks.py](../scripts/check_hooks.py) |
| Tests | [tests/test_hook_reliability.py](../tests/test_hook_reliability.py) (27), acceptance A12 |

## 1. What the hooks do

| Hook | When | Behaviour |
|---|---|---|
| `pre-push` | before a push | Blocks a push that carries a merge or squash of `test`, `stage` or `RS[0-9]*` into a feature, RS or RP branch, and direct pushes to protected branches. Prints a safe recovery: a backup branch, then `git reset --keep <merge-sha>^1`, never a force push |
| `post-merge` | after a local merge | Warns immediately when a shared branch was merged into a guarded branch, with the exact commit to reset to. Never blocks (exit 0) |

Both use the Python detector when it is available and fall back to pure shell otherwise.

## 2. Hook health (per clone)

`python scripts/check_hooks.py [--json] [--self-test]`

| Check | Finding |
|---|---|
| Hook exists | `HOOK_MISSING` |
| Executable | `HOOK_NOT_EXECUTABLE` |
| Checksum matches the expected version | `HOOK_MODIFIED` |
| Not corrupted (empty, no shebang, CRLF line endings, bash syntax error, not a regular file) | `HOOK_CORRUPTED` |
| Version current | `HOOK_OUTDATED`, `NO_EXPECTED_VERSION` |
| Runtime available | `BASH_MISSING`, `PYTHON_DETECTOR_UNAVAILABLE` (warning: shell fallback) |
| Still blocks (`--self-test`: temporary repository and bare remote; a push with a test merge must be refused) | `SELF_TEST_FAILED` |

Expected versions come from the lock, read in this order: `origin/main`, then `HEAD`, then the working tree. A
locally edited lock therefore cannot hide a locally edited hook.

## 3. Hook registration (per clone)

| Check | Finding |
|---|---|
| Hooks installed at all | `HOOKS_NOT_INSTALLED` |
| Disabled (`core.hooksPath` empty or `/dev/null`) | `HOOKS_DISABLED` |
| A hook renamed (for example `pre-push.disabled`) | `HOOK_DISABLED` |
| Incorrect path (missing, or another directory) | `INCORRECT_HOOKS_PATH` |
| Broken symlink (hooks directory or a hook) | `BROKEN_SYMLINK` |
| Copied into `.git/hooks` instead of using `core.hooksPath` | `COPY_INSTALL` (goes stale) |
| Set in several config scopes | `MULTIPLE_HOOKS_PATHS` (shows which scope wins) |

The check never changes git config. It prints the exact fix (RB-07), for example
`git -C <repo> config core.hooksPath .githooks`.

## 4. Hook validation (central)

| Check | Where | Finding |
|---|---|---|
| The committed lock matches the committed hooks | PR Validation: `check_hooks.py --verify-lock` | `LOCK_MISSING`, `LOCK_STALE`, `LOCK_CORRUPT` |
| Hooks are executable in git (mode 100755) | unit test | — |
| No workflow depends on hooks or hook data | unit test | — |
| No hook recommends an unsafe command | repository scan (A19) | — |

When a hook changes: edit it, run `python scripts/check_hooks.py --write-lock`, and commit both. Bump the version
header when the behaviour changes.

## 5. Hook audit records

Every execution appends one JSON line to `<git-common-dir>/release-governance/hook-audit.jsonl`, through an
`EXIT` trap in pure shell (no Python needed):

```json
{"timestamp":"2026-12-01T09:12:44Z","hook":"pre-push","result":"BLOCKED","user":"dev","git_branch":"feature/payment",
 "hook_version":"4","mode":"python","exit_code":1,"details":"TEST_MERGE_DETECTED ..."}
```

`result` is one of `PASSED`, `BLOCKED`, `WARNING`, `SKIPPED` or `ERROR`. If the log cannot be written, the hook still
works (tested). These records stay local by design. They can be forged, so they are never evidence; the
authoritative record of the same event is PR Validation's `REVERSE_MERGE_DETECTED`.

## 6. Onboarding a clone

```bash
git config core.hooksPath .githooks
python scripts/check_hooks.py --self-test        # HEALTHY
python scripts/check_clone_state.py              # CONSISTENT
```
