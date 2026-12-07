#!/usr/bin/env python3
"""Hook Reliability Framework - health check and registration verification for the developer hooks.

The hooks in .githooks/ are DEVELOPER SAFETY CONTROLS. They are never production governance controls:
no workflow depends on them, and a release is blocked by CI whether or not they ran. This tool tells a
developer (or a release manager, or onboarding) whether their safety net is really there.

Hook health check, per managed hook:
    exists                      HOOK_MISSING
    executable                  HOOK_NOT_EXECUTABLE (git silently ignores it)
    checksum = expected         HOOK_MODIFIED       (sha256 differs from .githooks/hooks.lock.json)
    not corrupted               HOOK_CORRUPTED      (empty, no shebang, CRLF line endings, bash syntax error)
    version current             HOOK_OUTDATED       (version header older than / different from expected)

Hook registration verification:
    hooks installed at all      HOOKS_NOT_INSTALLED (core.hooksPath unset and no managed hooks in .git/hooks)
    hooks disabled              HOOKS_DISABLED      (core.hooksPath empty, /dev/null or a file)
                                HOOK_DISABLED       (hook renamed *.disabled / *.off / *.sample / *.bak)
    incorrect path              INCORRECT_HOOKS_PATH (core.hooksPath missing on disk, or not these hooks)
    broken symlinks             BROKEN_SYMLINK      (hooks directory or a hook is a dangling symlink)

Expected versions and checksums come from .githooks/hooks.lock.json, taken from origin/main when available
(so an old branch reports its hooks as outdated), else from HEAD, else from the working tree.

Optional --self-test copies the INSTALLED hooks into a throw-away repository with a local bare remote and
proves behaviour: a push of a branch that merged `test` must be blocked, a clean push must succeed, and each
run must write a hook audit record.

Usage:
    python scripts/check_hooks.py [--repo .] [--self-test] [--json] [--output report.json] [--quiet]
    python scripts/check_hooks.py --write-lock        # maintainers: regenerate .githooks/hooks.lock.json
    python scripts/check_hooks.py --verify-lock       # CI: the lock matches the files in .githooks/

Exit codes: 0 healthy (warnings allowed), 1 problems found, 2 usage / infrastructure error.
The check is read-only for the repository: it prints remediation commands and never changes git config.
It appends one record to .git/release-governance/hook-audit.jsonl (same format as the hooks).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from governance_common import (  # noqa: E402
    EXIT_OK, EXIT_USAGE_OR_INFRA, EXIT_VALIDATION_FAILED, GitRepo, GovernanceError, iso, utc_now,
)

HOOKS_DIR = ".githooks"
LOCK_NAME = "hooks.lock.json"
LOCK_PATH = f"{HOOKS_DIR}/{LOCK_NAME}"
MANAGED_HOOKS = ("pre-push", "post-merge")
SUPPORT_FILES = ("_hook_audit.sh",)
VERSION_RE = re.compile(r"^# release-governance-hook-version: *(\S+) *$", re.M)
DISABLED_SUFFIXES = (".disabled", ".off", ".sample", ".bak", ".orig")
AUDIT_FILE = "release-governance/hook-audit.jsonl"

ERROR, WARNING, INFO = "ERROR", "WARNING", "INFO"


@dataclass
class Finding:
    code: str
    severity: str
    message: str
    hook: str | None = None
    remedy: str | None = None


@dataclass
class HookStatus:
    hook: str
    path: str
    state: str = "OK"
    installed_version: str | None = None
    expected_version: str | None = None
    sha256: str | None = None
    expected_sha256: str | None = None
    findings: list[str] = field(default_factory=list)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def header_version(data: bytes) -> str | None:
    m = VERSION_RE.search(data.decode("utf-8", errors="replace"))
    return m.group(1) if m else None


def _version_key(v: str | None) -> tuple:
    return tuple(int(p) if p.isdigit() else p for p in re.split(r"[.\-]", v or "0"))


# --------------------------------------------------------------------------- #
# Lock file
# --------------------------------------------------------------------------- #
def build_lock(hooks_dir: Path) -> dict[str, Any]:
    lock: dict[str, Any] = {"schema_version": "1.0",
                            "generated_by": "python scripts/check_hooks.py --write-lock",
                            "hooks": {}, "support_files": {}}
    for name in MANAGED_HOOKS:
        data = (hooks_dir / name).read_bytes()
        version = header_version(data)
        if not version:
            raise GovernanceError(f"{hooks_dir / name} has no '# release-governance-hook-version:' header")
        lock["hooks"][name] = {"version": version, "sha256": sha256_bytes(data)}
    for name in SUPPORT_FILES:
        data = (hooks_dir / name).read_bytes()
        lock["support_files"][name] = {"version": header_version(data), "sha256": sha256_bytes(data)}
    return lock


def verify_lock(hooks_dir: Path) -> list[Finding]:
    """The committed lock describes exactly the committed hook files (run in CI)."""
    path = hooks_dir / LOCK_NAME
    if not path.exists():
        return [Finding("LOCK_MISSING", ERROR, f"{path} does not exist", remedy="python scripts/check_hooks.py --write-lock")]
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return [Finding("LOCK_CORRUPT", ERROR, f"{path} is not valid JSON: {exc}")]
    actual = build_lock(hooks_dir)
    findings = []
    for section in ("hooks", "support_files"):
        for name, want in actual[section].items():
            have = lock.get(section, {}).get(name)
            if have != want:
                findings.append(Finding("LOCK_STALE", ERROR, f"{LOCK_NAME} does not match {HOOKS_DIR}/{name} "
                                        f"(lock {have}, file {want})", hook=name,
                                        remedy="bump the version header if behaviour changed, then "
                                               "python scripts/check_hooks.py --write-lock"))
    return findings


def load_expected(repo: GitRepo, worktree: Path) -> tuple[dict[str, Any] | None, str]:
    for ref in ("origin/main", "refs/remotes/origin/main", "main", "HEAD"):
        proc = repo._run(["cat-file", "-p", f"{ref}:{LOCK_PATH}"], check=False)
        if proc.returncode == 0:
            try:
                return json.loads(proc.stdout), ref
            except ValueError:
                continue
    local = worktree / LOCK_PATH
    if local.exists():
        try:
            return json.loads(local.read_text(encoding="utf-8")), "working tree"
        except ValueError:
            pass
    return None, "none"


# --------------------------------------------------------------------------- #
# Registration
# --------------------------------------------------------------------------- #
def _config_entries(repo: GitRepo) -> list[tuple[str, str]]:
    proc = repo._run(["config", "--show-origin", "--get-all", "core.hooksPath"], check=False)
    entries = []
    for line in proc.stdout.splitlines():
        origin, _, value = line.partition("\t")
        entries.append((origin, value))
    return entries


def _effective_hooks_dir(repo: GitRepo) -> Path:
    proc = repo._run(["rev-parse", "--path-format=absolute", "--git-path", "hooks"], check=False)
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip())
    out = repo._run(["rev-parse", "--git-path", "hooks"]).stdout.strip()
    return (repo.path / out).resolve() if not os.path.isabs(out) else Path(out)


def check_registration(repo: GitRepo, worktree: Path) -> tuple[Path | None, list[Finding], dict[str, Any]]:
    findings: list[Finding] = []
    entries = _config_entries(repo)
    info: dict[str, Any] = {"core.hooksPath": entries[-1][1] if entries else None,
                            "configured_in": entries[-1][0] if entries else None,
                            "all_settings": [{"origin": o, "value": v} for o, v in entries]}
    install = f"git -C {worktree} config core.hooksPath {HOOKS_DIR}"
    repo_hooks = (worktree / HOOKS_DIR).resolve()

    if len({v for _, v in entries}) > 1:
        findings.append(Finding("MULTIPLE_HOOKS_PATHS", WARNING,
                                "core.hooksPath is set in several places; the last one wins: "
                                + "; ".join(f"{o} = {v!r}" for o, v in entries)))

    if entries:
        origin, value = entries[-1]
        scope_hint = "" if origin.startswith("file:.git/config") else f" (set in {origin})"
        if value.strip() in ("", "/dev/null", "NUL", "nul"):
            findings.append(Finding("HOOKS_DISABLED", ERROR, f"core.hooksPath is {value!r}{scope_hint}: all hooks are off",
                                    remedy=f"git config --unset core.hooksPath (in the scope shown), then {install}"))
            return None, findings, info
    hooks_dir = _effective_hooks_dir(repo)
    info["effective_hooks_dir"] = str(hooks_dir)

    # git resolves symlinks in the path it reports, so also inspect the configured value itself.
    candidates = [hooks_dir]
    if entries:
        raw = Path(os.path.expanduser(entries[-1][1]))
        candidates.insert(0, raw if raw.is_absolute() else worktree / raw)
    for candidate in candidates:
        if os.path.islink(candidate) and not candidate.exists():
            findings.append(Finding("BROKEN_SYMLINK", ERROR, f"hooks directory {candidate} is a symlink to a "
                                    f"missing target ({os.readlink(candidate)})", remedy=install))
            return None, findings, info
    if hooks_dir.exists() and not hooks_dir.is_dir():
        findings.append(Finding("HOOKS_DISABLED", ERROR, f"hooks path {hooks_dir} is a file, not a directory",
                                remedy=install))
        return None, findings, info
    if not entries:
        present = [h for h in MANAGED_HOOKS if os.path.lexists(hooks_dir / h)]
        if not present:
            findings.append(Finding("HOOKS_NOT_INSTALLED", ERROR,
                                    f"core.hooksPath is not set and {hooks_dir} has none of {', '.join(MANAGED_HOOKS)}",
                                    remedy=install))
            return None, findings, info
        findings.append(Finding("COPY_INSTALL", WARNING,
                                f"hooks are installed as copies/links in {hooks_dir}; copies go stale when the "
                                "repository's hooks change", remedy=install))
        return hooks_dir, findings, info
    if not hooks_dir.exists():
        findings.append(Finding("INCORRECT_HOOKS_PATH", ERROR, f"core.hooksPath points to {hooks_dir}, which does "
                                f"not exist (set in {entries[-1][0]})", remedy=install))
        return None, findings, info
    if hooks_dir.resolve() != repo_hooks:
        findings.append(Finding("INCORRECT_HOOKS_PATH", WARNING,
                                f"core.hooksPath points to {hooks_dir} instead of this repository's {HOOKS_DIR}/ "
                                f"(set in {entries[-1][0]}); the hooks there are checked below", remedy=install))
    return hooks_dir, findings, info


# --------------------------------------------------------------------------- #
# Health
# --------------------------------------------------------------------------- #
def _bash_syntax_ok(path: Path) -> tuple[bool, str]:
    bash = shutil.which("bash")
    if not bash:
        return True, "bash not found; syntax not checked"
    proc = subprocess.run([bash, "-n", str(path)], capture_output=True, text=True, check=False)
    return proc.returncode == 0, proc.stderr.strip()


def check_file(name: str, path: Path, expected: dict[str, Any] | None, *, must_execute: bool,
               findings: list[Finding], worktree: Path) -> HookStatus:
    status = HookStatus(hook=name, path=str(path))
    restore = (f"git -C {worktree} diff origin/main -- {HOOKS_DIR}/{name}  # inspect, then: "
               f"git -C {worktree} restore --source=origin/main -- {HOOKS_DIR}/{name}")

    def add(code: str, severity: str, message: str, remedy: str | None = None) -> None:
        findings.append(Finding(code, severity, message, hook=name, remedy=remedy))
        status.findings.append(code)
        if severity == ERROR or status.state == "OK":
            status.state = code

    if os.path.islink(path) and not path.exists():
        add("BROKEN_SYMLINK", ERROR, f"{path} is a symlink to a missing target ({os.readlink(path)})",
            remedy=f"git -C {worktree} config core.hooksPath {HOOKS_DIR}")
        return status
    if not path.exists():
        disabled = [s for s in DISABLED_SUFFIXES if (path.parent / (name + s)).exists()]
        if disabled:
            add("HOOK_DISABLED", ERROR, f"{name} is disabled (found {name}{disabled[0]})",
                remedy=f"git -C {worktree} config core.hooksPath {HOOKS_DIR}")
        else:
            add("HOOK_MISSING", ERROR if must_execute else WARNING, f"{path} does not exist",
                remedy=f"git -C {worktree} config core.hooksPath {HOOKS_DIR}" if must_execute else restore)
        return status
    if not path.is_file():
        add("HOOK_CORRUPTED", ERROR, f"{path} is not a regular file")
        return status

    data = path.read_bytes()
    status.sha256 = sha256_bytes(data)
    status.installed_version = header_version(data)
    if expected:
        status.expected_version = expected.get("version")
        status.expected_sha256 = expected.get("sha256")

    if must_execute and not os.access(path, os.X_OK):
        add("HOOK_NOT_EXECUTABLE", ERROR, f"{path} is not executable: git ignores it without running it",
            remedy=f"chmod +x {path}")

    corrupt = []
    if not data.strip():
        corrupt.append("file is empty")
    if must_execute and not data.startswith(b"#!"):
        corrupt.append("no shebang line")
    if b"\r\n" in data:
        corrupt.append("CRLF line endings (bash fails on \\r)")
    if data.strip():
        ok, err = _bash_syntax_ok(path)
        if not ok:
            corrupt.append(f"bash syntax error: {err.splitlines()[0] if err else 'unknown'}")
    if corrupt:
        add("HOOK_CORRUPTED", ERROR, f"{path}: " + "; ".join(corrupt), remedy=restore)

    if expected is None:
        add("NO_EXPECTED_VERSION", WARNING, f"{LOCK_NAME} has no entry for {name}; checksum not verified")
        return status
    if status.installed_version is None:
        if not corrupt:
            add("HOOK_MODIFIED", ERROR, f"{path} has no version header: not a release-governance hook, or edited",
                remedy=restore)
        return status
    if status.installed_version != status.expected_version:
        older = _version_key(status.installed_version) < _version_key(status.expected_version)
        add("HOOK_OUTDATED", ERROR if older else WARNING,
            f"{name} version {status.installed_version} installed, {status.expected_version} expected"
            + ("" if older else " (installed is newer: your branch changes the hooks)"),
            remedy=f"git -C {worktree} merge origin/main   # brings the current hooks")
        return status
    if status.sha256 != status.expected_sha256 and not corrupt:
        add("HOOK_MODIFIED", ERROR, f"{path} checksum {status.sha256[:12]} does not match version "
            f"{status.expected_version} ({(status.expected_sha256 or '')[:12]}): locally modified or damaged",
            remedy=restore)
    return status


def check_environment(findings: list[Finding]) -> dict[str, Any]:
    env: dict[str, Any] = {"bash": shutil.which("bash")}
    mode = "fallback"
    for candidate in ("python3", "python", "py"):
        exe = shutil.which(candidate)
        if not exe:
            continue
        proc = subprocess.run([exe, "-c", "import yaml, jsonschema"], capture_output=True, check=False)
        if proc.returncode == 0:
            mode, env["python"] = "python", exe
            break
    env["detector_mode"] = mode
    if not env["bash"]:
        findings.append(Finding("BASH_MISSING", ERROR, "bash is not on PATH: the hooks cannot run"))
    if mode == "fallback":
        findings.append(Finding("PYTHON_DETECTOR_UNAVAILABLE", WARNING,
                                "no python with PyYAML + jsonschema on PATH: hooks use the shell fallback "
                                "(message and structural checks only)", remedy="pip install -r requirements.txt"))
    return env


# --------------------------------------------------------------------------- #
# Self-test: the installed hooks really block
# --------------------------------------------------------------------------- #
def self_test(hooks_dir: Path, worktree: Path) -> tuple[bool, list[str]]:
    log: list[str] = []
    with tempfile.TemporaryDirectory(prefix="hook-selftest-") as tmp:
        root = Path(tmp)
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_AUTHOR_NAME": "Hook Self-test", "GIT_AUTHOR_EMAIL": "selftest@example.invalid",
               "GIT_COMMITTER_NAME": "Hook Self-test", "GIT_COMMITTER_EMAIL": "selftest@example.invalid"}

        def git(*args: str, cwd: Path = root / "work", check: bool = True) -> subprocess.CompletedProcess:
            proc = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=False)
            if check and proc.returncode != 0:
                raise GovernanceError(f"self-test setup: git {' '.join(args)}: {proc.stderr.strip()}")
            return proc

        installed = root / "hooks"
        installed.mkdir()
        for name in (*MANAGED_HOOKS, *SUPPORT_FILES):
            src = hooks_dir / name
            if src.exists():
                shutil.copy2(src, installed / name)        # keeps the mode: a non-executable hook stays ignored
        git("init", "-q", "--bare", "-b", "main", str(root / "origin.git"), cwd=root)
        (root / "work").mkdir()
        git("init", "-q", "-b", "main")
        if (worktree / "scripts").is_dir():               # lets the hooks use the Python detector if available
            shutil.copytree(worktree / "scripts", root / "work" / "scripts",
                            ignore=shutil.ignore_patterns("__pycache__"))
        (root / "work" / ".gitignore").write_text("scripts/\n")
        (root / "work" / "app.txt").write_text("app\n")
        git("add", "app.txt", ".gitignore"); git("commit", "-q", "-m", "initial")
        git("remote", "add", "origin", str(root / "origin.git"))
        git("push", "-q", "origin", "main")
        git("switch", "-q", "-c", "feature/other")
        (root / "work" / "other.txt").write_text("failed feature\n")
        git("add", "other.txt"); git("commit", "-q", "-m", "OTHER: failed UAT")
        git("switch", "-q", "-c", "test", "main")
        git("merge", "-q", "--no-ff", "-m", "Merge branch 'feature/other' into test", "feature/other")
        git("push", "-q", "origin", "test")
        git("switch", "-q", "-c", "feature/clean", "main")
        (root / "work" / "clean.txt").write_text("clean\n")
        git("add", "clean.txt"); git("commit", "-q", "-m", "CLEAN: own work")
        git("switch", "-q", "-c", "feature/dirty", "main")
        (root / "work" / "dirty.txt").write_text("dirty\n")
        git("add", "dirty.txt"); git("commit", "-q", "-m", "DIRTY: own work")
        git("merge", "-q", "--no-ff", "-m", "sync with QA", "test")       # custom message: structural check needed
        git("config", "core.hooksPath", str(installed))

        dirty = git("push", "origin", "feature/dirty", check=False)
        clean = git("push", "origin", "feature/clean", check=False)
        ok = True
        if dirty.returncode == 0:
            ok = False
            reason = ("hook did not run (not executable?)" if "ignored because it's not set as executable" in dirty.stderr
                      else "hook ran but allowed it")
            log.append(f"FAIL contaminated push was accepted: {reason}")
        else:
            log.append("ok   contaminated push (feature merged test) was blocked")
        if clean.returncode != 0:
            ok = False
            log.append(f"FAIL clean push was rejected: {clean.stderr.strip().splitlines()[-1:]}")
        else:
            log.append("ok   clean push was accepted")
        audit = root / "work" / ".git" / AUDIT_FILE
        records = []
        if audit.exists():
            for line in audit.read_text(encoding="utf-8").splitlines():
                try:
                    records.append(json.loads(line))
                except ValueError:
                    ok = False
                    log.append(f"FAIL hook audit line is not valid JSON: {line[:80]}")
        results = [r.get("result") for r in records if r.get("hook") == "pre-push"]
        if results[-2:] == ["BLOCKED", "PASSED"]:
            log.append("ok   hook audit records written (BLOCKED, PASSED)")
        else:
            ok = False
            log.append(f"FAIL expected hook audit records BLOCKED, PASSED; found {results}")
        mode = "fallback" if "shell fallback" in dirty.stderr else "python"
        log.append(f"info detector mode used: {mode}")
    return ok, log


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def run_checks(worktree: Path, *, run_self_test: bool = False) -> dict[str, Any]:
    repo = GitRepo(worktree)
    if not repo.is_repository():
        raise GovernanceError(f"{worktree} is not a git repository")
    findings: list[Finding] = []
    expected, source = load_expected(repo, worktree)
    if expected is None:
        findings.append(Finding("LOCK_MISSING", ERROR, f"no {LOCK_PATH} found on origin/main, HEAD or the working tree"))
        expected = {"hooks": {}, "support_files": {}}
    hooks_dir, reg_findings, registration = check_registration(repo, worktree)
    findings.extend(reg_findings)
    statuses: list[HookStatus] = []
    if hooks_dir is not None:
        for name in MANAGED_HOOKS:
            statuses.append(check_file(name, hooks_dir / name, expected.get("hooks", {}).get(name),
                                       must_execute=True, findings=findings, worktree=worktree))
        for name in SUPPORT_FILES:
            path = hooks_dir / name
            if not path.exists() and (worktree / HOOKS_DIR / name).exists():
                path = worktree / HOOKS_DIR / name                # hooks fall back to the repository copy
            statuses.append(check_file(name, path, expected.get("support_files", {}).get(name),
                                       must_execute=False, findings=findings, worktree=worktree))
    environment = check_environment(findings)
    report: dict[str, Any] = {
        "tool": "check_hooks", "generated_at": iso(utc_now()), "repository": str(worktree),
        "expected_from": source, "registration": registration, "environment": environment,
        "hooks": [asdict(s) for s in statuses], "findings": [asdict(f) for f in findings],
    }
    if run_self_test:
        if hooks_dir is None:
            report["self_test"] = {"passed": False, "log": ["skipped: hooks are not installed"]}
        else:
            passed, log = self_test(hooks_dir, worktree)
            report["self_test"] = {"passed": passed, "log": log}
            if not passed:
                findings.append(Finding("SELF_TEST_FAILED", ERROR, "installed hooks did not behave as expected: "
                                        + " | ".join(l for l in log if l.startswith("FAIL"))))
                report["findings"] = [asdict(f) for f in findings]
    errors = [f for f in findings if f.severity == ERROR]
    report["healthy"] = not errors
    report["summary"] = {"errors": len(errors), "warnings": sum(f.severity == WARNING for f in findings)}
    return report


def write_audit_record(worktree: Path, report: dict[str, Any]) -> None:
    """Same record format as the hooks (see .githooks/_hook_audit.sh). Never fails the check."""
    try:
        repo = GitRepo(worktree)
        common = repo._run(["rev-parse", "--path-format=absolute", "--git-common-dir"]).stdout.strip()
        branch = repo._run(["symbolic-ref", "--short", "-q", "HEAD"], check=False).stdout.strip() or "(detached)"
        user = repo._run(["config", "--get", "user.name"], check=False).stdout.strip() \
            or os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"
        record = {"timestamp": report["generated_at"], "hook": "check_hooks",
                  "result": "HEALTHY" if report["healthy"] else "UNHEALTHY", "user": user, "git_branch": branch,
                  "hook_version": None, "mode": report["environment"].get("detector_mode"),
                  "exit_code": EXIT_OK if report["healthy"] else EXIT_VALIDATION_FAILED,
                  "details": ",".join(sorted({f["code"] for f in report["findings"] if f["severity"] != INFO}))}
        path = Path(common) / AUDIT_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    except (OSError, GovernanceError) as exc:
        print(f"[release-governance] hook audit record not written: {exc}", file=sys.stderr)


def render(report: dict[str, Any]) -> str:
    lines = [f"Hook health: {'HEALTHY' if report['healthy'] else 'UNHEALTHY'} "
             f"({report['summary']['errors']} error(s), {report['summary']['warnings']} warning(s))",
             f"  hooks path : {report['registration'].get('effective_hooks_dir') or '-'} "
             f"(core.hooksPath = {report['registration'].get('core.hooksPath')!r})",
             f"  expected   : {LOCK_PATH} from {report['expected_from']}",
             f"  detector   : {report['environment'].get('detector_mode')}", ""]
    for h in report["hooks"]:
        lines.append(f"  {h['hook']:<15} {h['state']:<20} version {h['installed_version'] or '-'}"
                     f" (expected {h['expected_version'] or '-'})")
    if report["findings"]:
        lines.append("")
    for f in report["findings"]:
        lines.append(f"[{f['severity']}] {f['code']}: {f['message']}")
        if f.get("remedy"):
            lines.append(f"          fix: {f['remedy']}")
    if "self_test" in report:
        lines += ["", "Self-test:"] + [f"  {l}" for l in report["self_test"]["log"]]
    lines += ["", "Hooks are developer safety controls. CI blocks unsafe releases whether or not they run."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--self-test", action="store_true", help="prove the installed hooks block a bad push")
    parser.add_argument("--json", action="store_true", help="print the JSON report")
    parser.add_argument("--output", type=Path, help="write the JSON report to this file")
    parser.add_argument("--quiet", action="store_true", help="print only when unhealthy")
    parser.add_argument("--no-audit", action="store_true", help="do not append a hook audit record")
    parser.add_argument("--write-lock", action="store_true", help=f"regenerate {LOCK_PATH} (maintainers)")
    parser.add_argument("--verify-lock", action="store_true", help=f"verify {LOCK_PATH} matches {HOOKS_DIR}/ (CI)")
    args = parser.parse_args(argv)
    worktree = args.repo.resolve()
    try:
        top = GitRepo(worktree)._run(["rev-parse", "--show-toplevel"], check=False).stdout.strip()
        if top:
            worktree = Path(top)
        if args.write_lock:
            lock = build_lock(worktree / HOOKS_DIR)
            (worktree / LOCK_PATH).write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
            print(f"wrote {worktree / LOCK_PATH}")
            return EXIT_OK
        if args.verify_lock:
            problems = verify_lock(worktree / HOOKS_DIR)
            for f in problems:
                print(f"[{f.severity}] {f.code}: {f.message}" + (f"\n          fix: {f.remedy}" if f.remedy else ""))
            if not problems:
                print(f"{LOCK_PATH} matches {HOOKS_DIR}/")
            return EXIT_VALIDATION_FAILED if problems else EXIT_OK
        report = run_checks(worktree, run_self_test=args.self_test)
    except GovernanceError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return EXIT_USAGE_OR_INFRA
    if not args.no_audit:
        write_audit_record(worktree, report)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report, indent=2))
    elif not (args.quiet and report["healthy"]):
        print(render(report))
    return EXIT_OK if report["healthy"] else EXIT_VALIDATION_FAILED


if __name__ == "__main__":
    sys.exit(main())
