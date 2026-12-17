#!/usr/bin/env python3
"""Shared library for the Enterprise Release Governance toolkit.

Provides:
  * Safe YAML/JSON loaders that reject duplicate keys (a classic source of
    silently conflicting governance data).
  * JSON-Schema validation helpers.
  * ValidationResult - an error/warning accumulator.
  * GitRepo - a READ-ONLY git wrapper. Only allow-listed, non-mutating
    sub-commands can be executed, so no governance script can ever run
    `reset --hard`, `clean -fd`, `push --force` or any other destructive op.
  * AuditLogger - a tamper-evident, hash-chained JSONL audit writer.
  * GitHub Actions helpers (annotations, step summary).
"""
from __future__ import annotations

import datetime as _dt
import getpass
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

import yaml
from jsonschema import Draft202012Validator, FormatChecker

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_DIR = REPO_ROOT / "schemas"
DATA_DIR = REPO_ROOT / "release-data"
DEFAULT_MANIFEST = DATA_DIR / "release-manifest.yaml"
DEFAULT_REGISTRY = DATA_DIR / "uat-registry.json"
DEFAULT_APPROVERS = DATA_DIR / "uat-approvers.json"
MANIFEST_SCHEMA = SCHEMA_DIR / "release-manifest.schema.json"
REGISTRY_SCHEMA = SCHEMA_DIR / "uat-registry.schema.json"

EXIT_OK = 0
EXIT_VALIDATION_FAILED = 1
EXIT_USAGE_OR_INFRA = 2
EXIT_AUDIT_FAILURE = 3

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ZERO_SHA = "0" * 40
GENESIS_HASH = "0" * 64


# --------------------------------------------------------------------------- #
# Errors and results
# --------------------------------------------------------------------------- #
class GovernanceError(Exception):
    """Unrecoverable infrastructure problem (git failure, unreadable file)."""


class DataLoadError(GovernanceError):
    """A governance data file is missing, unreadable or corrupt."""


class AuditError(GovernanceError):
    """The audit trail could not be written while it was mandatory."""


@dataclass
class ValidationResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        return not self.errors

    def error(self, message: str) -> None:
        self.errors.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def extend(self, other: "ValidationResult", prefix: str = "") -> None:
        self.errors.extend(f"{prefix}{e}" for e in other.errors)
        self.warnings.extend(f"{prefix}{w}" for w in other.warnings)

    def to_dict(self) -> dict[str, Any]:
        return {"valid": self.valid, "errors": list(self.errors), "warnings": list(self.warnings)}


# --------------------------------------------------------------------------- #
# Time helpers
# --------------------------------------------------------------------------- #
def utc_now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def iso(ts: _dt.datetime) -> str:
    return ts.astimezone(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def parse_timestamp(value: Any) -> _dt.datetime:
    """Parse an ISO-8601 timestamp. Naive timestamps are rejected (ambiguous)."""
    if isinstance(value, _dt.datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = _dt.datetime.fromisoformat(text)
    else:
        raise ValueError(f"not a timestamp: {value!r}")
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp without timezone: {value!r}")
    return parsed


# --------------------------------------------------------------------------- #
# Safe loaders
# --------------------------------------------------------------------------- #
class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that raises on duplicate mapping keys."""


def _construct_unique_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False):
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark,
                f"duplicate key '{key}' (conflicting data)", key_node.start_mark)
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def _stringify_dates(obj: Any) -> Any:
    """YAML turns unquoted timestamps into datetime objects; normalise to strings."""
    if isinstance(obj, dict):
        return {k: _stringify_dates(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_stringify_dates(v) for v in obj]
    if isinstance(obj, _dt.datetime):
        if obj.tzinfo is None:
            obj = obj.replace(tzinfo=_dt.timezone.utc)
        return iso(obj)
    if isinstance(obj, _dt.date):
        return obj.isoformat()
    return obj


def _read_text(path: Path) -> str:
    path = Path(path)
    if not path.exists():
        raise DataLoadError(f"file not found: {path}")
    if not path.is_file():
        raise DataLoadError(f"not a regular file: {path}")
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DataLoadError(f"cannot read {path}: {exc}") from exc


def load_yaml_file(path: Path) -> Any:
    text = _read_text(path)
    if not text.strip():
        raise DataLoadError(f"file is empty: {path}")
    try:
        return _stringify_dates(yaml.load(text, Loader=_UniqueKeyLoader))  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        raise DataLoadError(f"corrupt YAML in {path}: {exc}") from exc


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key '{key}' (conflicting data)")
        result[key] = value
    return result


def load_json_file(path: Path) -> Any:
    text = _read_text(path)
    if not text.strip():
        raise DataLoadError(f"file is empty: {path}")
    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_pairs)
    except (json.JSONDecodeError, ValueError) as exc:
        raise DataLoadError(f"corrupt JSON in {path}: {exc}") from exc


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def write_json(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)  # atomic on the same filesystem: no half-written reports


# --------------------------------------------------------------------------- #
# Schema validation
# --------------------------------------------------------------------------- #
def schema_errors(instance: Any, schema_path: Path) -> list[str]:
    schema = load_json_file(schema_path)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    messages = []
    for err in sorted(validator.iter_errors(instance), key=lambda e: list(map(str, e.absolute_path))):
        location = "/".join(str(p) for p in err.absolute_path) or "<root>"
        messages.append(f"SCHEMA: {location}: {err.message}")
    return messages


# --------------------------------------------------------------------------- #
# Execution context
# --------------------------------------------------------------------------- #
def current_actor() -> str:
    for var in ("GITHUB_ACTOR", "RELEASE_GOVERNANCE_ACTOR", "USER", "USERNAME"):
        if os.environ.get(var):
            return os.environ[var]
    try:
        return getpass.getuser()
    except Exception:  # pragma: no cover - platform specific
        return "unknown"


def run_context() -> dict[str, Any]:
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    ctx = {
        "executor": "github-actions" if in_actions else "local",
        "host": os.environ.get("RUNNER_NAME") or os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "unknown",
    }
    for key in ("GITHUB_REPOSITORY", "GITHUB_WORKFLOW", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT",
                "GITHUB_SHA", "GITHUB_REF", "GITHUB_EVENT_NAME", "GITHUB_SERVER_URL", "GITHUB_JOB"):
        if os.environ.get(key):
            ctx[key.lower().replace("github_", "")] = os.environ[key]
    return ctx


def _escape_annotation(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def annotate(level: str, message: str) -> None:
    """Emit a GitHub Actions annotation (no-op formatting locally)."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{level}::{_escape_annotation(message)}")
    else:
        print(f"[{level.upper()}] {message}", file=sys.stderr if level == "error" else sys.stdout)


def write_step_summary(markdown: str) -> None:
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(markdown + "\n")


# --------------------------------------------------------------------------- #
# Read-only git wrapper
# --------------------------------------------------------------------------- #
# Error code -> runbook entry (docs/operations-runbook.md) and the first safe action. Blocked reports and audit
# events carry this, so whoever sees the block also sees the documented recovery.
RECOVERY_RUNBOOK: dict[str, tuple[str, str]] = {
    "FORBIDDEN_BRANCH_FLOW": ("RB-01", "close the PR; shared branches are never merged into feature or release branches"),
    "TEST_MERGE_DETECTED": ("RB-02", "not pushed: backup branch, then reset --keep <merge-sha>^1; pushed: rebuild from the last approved commit"),
    "TEST_ARTIFACTS_PRESENT": ("RB-02", "rebuild the branch from the last approved commit"),
    "TEST_ONLY_COMMITS": ("RB-02", "rebuild the branch from the last approved commit"),
    "TEST_SQUASH_DETECTED": ("RB-02", "rebuild the branch from the last approved commit"),
    "TEST_MERGE_MESSAGE": ("RB-02", "check the merge; rebuild if it brought in a shared branch"),
    "REJECTED_CONTENT_INCLUDED": ("RB-03", "rebuild the release branch from approved commits only"),
    "TEST_ARTIFACTS_INCLUDED": ("RB-03", "rebuild the release branch from approved commits only"),
    "UNATTRIBUTED_COMMITS": ("RB-03", "rebuild the release branch from approved commits only"),
    "MANUAL_MERGE_RESOLUTION": ("RB-03", "resolve the conflict in the feature branch, re-test, rebuild the release"),
    "CONTAMINATED_APPROVAL": ("RB-04", "revoke the approval, rebuild the feature from its last clean commit, re-run UAT"),
    "TEST_MERGE_IN_APPROVED": ("RB-04", "revoke the approval, rebuild the feature from its last clean commit, re-run UAT"),
    "CHERRY_PICKED_FORBIDDEN_CHANGE": ("RB-05", "drop the copied commit and rebuild"),
    "FOREIGN_CHANGE_COPIED": ("RB-05", "rebuild the feature from its last clean commit (no test merge, no rebase over it) and re-run UAT"),
    "UNTRACEABLE_COMMITS": ("RB-15", "remove the commit or give it a feature, PR, UAT approval and authorised approver"),
    "TRACEABILITY": ("RB-15", "complete the missing link named in the traceability report"),
    "CERT_STALE": ("RB-14", "let the gate run again on the new release head"),
    "CERT_TAMPERED": ("RB-14", "security event: keep the artifact, re-run the gate from a fresh run"),
    "UNTESTED_APPROVAL": ("RB-11", "deploy the approved commit to Stage via an RS branch and re-run UAT"),
}


def recovery_for(messages: Sequence[str]) -> list[dict[str, str]]:
    """Distinct recovery steps for error messages of the form '[PREFIX/]CODE: text'."""
    seen: dict[str, dict[str, str]] = {}
    for message in messages:
        code = message.split(":", 1)[0].split("/")[-1].strip()
        if code in RECOVERY_RUNBOOK and code not in seen:
            runbook, action = RECOVERY_RUNBOOK[code]
            seen[code] = {"code": code, "runbook": runbook, "action": action,
                          "see": f"docs/operations-runbook.md#{runbook.lower()}"}
    return list(seen.values())


# Environment variables that redirect what git reads (repository, objects, refs, history, diff programs).
UNSAFE_GIT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                  "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_REPLACE_REF_BASE", "GIT_SHALLOW_FILE", "GIT_NAMESPACE",
                  "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS",
                  "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_NO_REPLACE_OBJECTS", "GIT_GRAFT_FILE")


def safe_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k not in UNSAFE_GIT_ENV and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_GRAFT_FILE"] = os.devnull
    return env


class GitRepo:
    """Read-only access to a git repository.

    Every invocation is checked against READ_ONLY_COMMANDS. Destructive or
    history-rewriting commands (reset, clean, push, checkout, rebase, ...)
    are impossible through this class by construction.
    """

    READ_ONLY_COMMANDS = frozenset({
        "rev-parse", "rev-list", "merge-base", "cat-file", "log",
        "for-each-ref", "patch-id", "diff-tree", "symbolic-ref",
        "ls-remote",                      # reads the central server's refs (check_clone_state.py); never writes
    })

    def __init__(self, path: Path | str = ".") -> None:
        self.path = Path(path).resolve()
        self._central_refs: bool | None = None

    @property
    def central_refs(self) -> bool:
        """True when the clone has an `origin` remote: short branch names then resolve ONLY to origin/<name>.

        Every clone (developer A, developer B, release manager, fresh CI clone) must reach the same verdict, so a
        local branch that was never pushed - or that differs from the server - must never count as `test`,
        `stage`, an RS[0-9]* Stage deployment or a release. Explicit refs (refs/heads/x) and SHAs still work.
        A repository without a remote (local sandbox) keeps the local fallback."""
        if self._central_refs is None:
            proc = self._run(["config", "--get", "remote.origin.url"], check=False)
            self._central_refs = proc.returncode == 0 and bool(proc.stdout.strip())
        return self._central_refs

    # `git config` can write; only these reading forms are allowed (used by check_hooks.py).
    READ_ONLY_CONFIG_FLAGS = frozenset({"--get", "--get-all", "--show-origin", "--show-scope", "--path"})

    def _run(self, args: Sequence[str], input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
        if args and args[0] == "config":
            flags = [a for a in args[1:] if a.startswith("-")]
            if not flags or not set(flags) <= self.READ_ONLY_CONFIG_FLAGS or not {"--get", "--get-all"} & set(flags):
                raise GovernanceError(f"refusing git config without a read-only form: {list(args)}")
        elif not args or args[0] not in self.READ_ONLY_COMMANDS:
            raise GovernanceError(f"refusing non read-only git command: {args[:1]}")
        # Task 9 - local metadata tampering: the history the tools judge must be the real object graph.
        #   --no-replace-objects   ignore refs/replace/* (git replace can hide a test merge)
        #   GIT_GRAFT_FILE         ignore .git/info/grafts (same effect, older mechanism)
        #   core.fsmonitor=false   never run a repository-configured program
        #   scrubbed GIT_* env     no redirection of the repository, objects, refs or shallow file
        cmd = ["git", "--no-replace-objects", "-C", str(self.path), "-c", "core.quotepath=off",
               "-c", "log.showSignature=false", "-c", "core.fsmonitor=false", *args]
        try:
            proc = subprocess.run(cmd, input=input_text, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", check=False, env=safe_git_env())
        except FileNotFoundError as exc:
            raise GovernanceError("git executable not found on PATH") from exc
        if check and proc.returncode != 0:
            raise GovernanceError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
        return proc

    def is_repository(self) -> bool:
        return self._run(["rev-parse", "--git-dir"], check=False).returncode == 0

    def git_dir(self) -> Path:
        out = self._run(["rev-parse", "--absolute-git-dir"]).stdout.strip()
        return Path(out)

    def is_shallow(self) -> bool:
        return self._run(["rev-parse", "--is-shallow-repository"]).stdout.strip() == "true"

    def resolve(self, ref: str | None) -> str | None:
        if not ref:
            return None
        if self.central_refs and _is_short_branch_name(ref):
            # Task 7: a short branch name means the CENTRAL branch (origin/<name>) in every clone. A local branch
            # of that name may be unpushed or diverged and must not change the verdict; one that exists only
            # locally does not resolve at all. Pass refs/heads/<name> to mean the local branch explicitly.
            if self._ref_exists(f"refs/remotes/origin/{ref}"):
                ref = f"refs/remotes/origin/{ref}"
            elif self._ref_exists(f"refs/heads/{ref}"):
                return None
        proc = self._run(["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"], check=False)
        sha = proc.stdout.strip()
        return sha if proc.returncode == 0 and SHA_RE.match(sha) else None

    def _ref_exists(self, full_ref: str) -> bool:
        return self._run(["rev-parse", "--verify", "--quiet", full_ref], check=False).returncode == 0

    def resolve_first(self, candidates: Iterable[str]) -> tuple[str | None, str | None]:
        candidates = list(candidates)
        if self.central_refs and any(c.startswith("refs/remotes/origin/") for c in candidates):
            # Expanded short name (ref_candidates): only the central, remote-tracking form counts.
            candidates = [c for c in candidates if c.startswith("refs/remotes/origin/")]
        for candidate in candidates:
            sha = self.resolve(candidate)
            if sha:
                return candidate, sha
        return None, None

    def commit_exists(self, sha: str) -> bool:
        return self._run(["cat-file", "-e", f"{sha}^{{commit}}"], check=False).returncode == 0

    def rev_list(self, include: Sequence[str], exclude: Sequence[str] = (), *, first_parent: bool = False,
                 merges_only: bool = False, no_merges: bool = False) -> list[str]:
        if not include:
            return []
        args = ["rev-list"]
        if first_parent:
            args.append("--first-parent")
        if merges_only:
            args.append("--merges")
        if no_merges:
            args.append("--no-merges")
        args.append("--stdin")
        revs = "\n".join([*include, *(f"^{e}" for e in exclude if e)]) + "\n"
        out = self._run(args, input_text=revs).stdout
        return [line for line in out.splitlines() if line]

    def parents(self, sha: str) -> list[str]:
        out = self._run(["rev-list", "--parents", "-n", "1", sha]).stdout.split()
        return out[1:]

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        proc = self._run(["merge-base", "--is-ancestor", ancestor, descendant], check=False)
        if proc.returncode in (0, 1):
            return proc.returncode == 0
        raise GovernanceError(f"merge-base failed: {proc.stderr.strip()}")

    def commit_info(self, shas: Sequence[str]) -> dict[str, dict[str, str]]:
        if not shas:
            return {}
        fmt = "%H%x1f%an%x1f%ae%x1f%cI%x1f%s"
        out = self._run(["log", "--no-walk=unsorted", "--stdin", f"--format={fmt}"],
                        input_text="\n".join(shas) + "\n").stdout
        info = {}
        for line in out.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 5:
                info[parts[0]] = {"author": parts[1], "email": parts[2], "date": parts[3], "subject": parts[4]}
        return info

    def subject(self, sha: str) -> str:
        return self._run(["log", "-1", "--format=%s", sha]).stdout.strip()

    def message(self, sha: str) -> str:
        return self._run(["log", "-1", "--format=%B", sha]).stdout

    def patch_ids(self, shas: Sequence[str]) -> dict[str, str]:
        """Map commit -> stable patch-id (content fingerprint, survives cherry-pick)."""
        if not shas:
            return {}
        diff = self._run(["log", "--no-walk=unsorted", "--stdin", "-p", "--no-merges", "--no-color",
                          "--no-ext-diff", "--no-decorate", "--no-textconv"],
                         input_text="\n".join(shas) + "\n").stdout
        if not diff.strip():
            return {}
        out = self._run(["patch-id", "--stable"], input_text=diff).stdout
        result = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 2:
                result[parts[1]] = parts[0]
        return result

    def net_patch_id(self, base: str, sha: str) -> str | None:
        """patch-id of the combined change of `sha` since its merge-base with `base`
        (what a squash merge of that commit would contain)."""
        mb = self._run(["merge-base", base, sha], check=False).stdout.strip()
        if not mb:
            return None
        diff = self._run(["diff-tree", "-p", "--no-color", "--no-ext-diff", "--no-textconv", mb, sha]).stdout
        if not diff.strip():
            return None
        out = self._run(["patch-id", "--stable"], input_text=diff).stdout.split()
        return out[0] if out else None

    def changed_paths(self, sha: str) -> list[str]:
        """Paths changed by a (non-merge) commit relative to its parent."""
        out = self._run(["diff-tree", "--no-commit-id", "-r", "--name-only", "--root", sha]).stdout
        return [line for line in out.splitlines() if line]

    def merge_conflict_paths(self, sha: str) -> list[str]:
        """Paths a merge commit changed relative to ALL parents (manual/evil resolution)."""
        out = self._run(["diff-tree", "--cc", "--no-commit-id", "-r", "--name-only", sha]).stdout
        return [line for line in out.splitlines() if line]

    def refs(self, patterns: Sequence[str]) -> dict[str, str]:
        out = self._run(["for-each-ref", "--format=%(refname) %(objectname)", *patterns]).stdout
        refs = {}
        for line in out.splitlines():
            name, _, sha = line.partition(" ")
            refs[name] = sha
        return refs

    def current_branch(self) -> str | None:
        proc = self._run(["symbolic-ref", "--short", "-q", "HEAD"], check=False)
        return proc.stdout.strip() or None


def is_pattern(name: str) -> bool:
    return any(ch in name for ch in "*?[")


# --------------------------------------------------------------------------- #
# Branch model of the client process
#   feature (any other name) -> test                 QA
#   stage + selected features -> RS<DDMMYYYY>[_x] -> stage   Stage release (UAT on Stage)
#   main + UAT-approved features -> RP<DDMMYYYY>[_x] -> main  Production release
# --------------------------------------------------------------------------- #
SHARED_BRANCHES = ("main", "test", "stage")
STAGE_RELEASE_GLOB = "RS[0-9]*"            # GitHub branch filters, bash `case` and fnmatch all accept this
PROD_RELEASE_GLOB = "RP[0-9]*"
RELEASE_GLOBS = (STAGE_RELEASE_GLOB, PROD_RELEASE_GLOB)
RELEASE_NAME_RE = re.compile(r"^(RS|RP)([0-9]{2})([0-9]{2})([0-9]{4})(?:_[A-Za-z0-9][A-Za-z0-9_-]*)?$")
RELEASE_NAME_FORMAT = "RS<DDMMYYYY> or RP<DDMMYYYY>, optionally _<suffix> (e.g. RS16122026, RP14122026_HOTFIX)"

MAIN, TEST, STAGE, STAGE_RELEASE, PROD_RELEASE, FEATURE = (
    "main", "test", "stage", "stage-release", "prod-release", "feature")


def branch_kind(name: str) -> str:
    """Classify a short branch name. Anything that is not shared or a release branch is a feature.

    Release branches are recognised by prefix + digit (RS1..., RP1...), so a malformed release name such as
    RS1612202 is still treated as a release branch and rejected by `release_name_problem`, while names like
    RS_2413601 or RP_HOTFIX_26112026 do not look like releases and count as features.
    """
    if name in SHARED_BRANCHES:
        return name
    if re.match(r"^RS[0-9]", name):
        return STAGE_RELEASE
    if re.match(r"^RP[0-9]", name):
        return PROD_RELEASE
    return FEATURE


def release_name_problem(name: str, kind: str | None = None) -> str | None:
    """None when `name` is a valid release branch name (of `kind`, if given), else the reason."""
    m = RELEASE_NAME_RE.match(name or "")
    if not m:
        return f"'{name}' is not a valid release branch name; expected {RELEASE_NAME_FORMAT}"
    if kind is not None and branch_kind(name) != kind:
        expected = "RS" if kind == STAGE_RELEASE else "RP"
        return f"'{name}' must start with {expected}<DDMMYYYY>"
    day, month, year = int(m.group(2)), int(m.group(3)), int(m.group(4))
    try:
        _dt.date(year, month, day)
    except ValueError:
        return f"'{name}' does not contain a real date (DDMMYYYY): {m.group(2)}{m.group(3)}{m.group(4)}"
    return None


def release_base_branch(release_branch: str) -> str | None:
    """The branch a release is cut from: stage for RS, main for RP."""
    kind = branch_kind(release_branch)
    return "stage" if kind == STAGE_RELEASE else "main" if kind == PROD_RELEASE else None


def expand_branches(repo: "GitRepo", names: Sequence[str], *, exclude: Iterable[str] = ()) -> tuple[
        list[tuple[str, str]], list[str]]:
    """Resolve branch names and glob patterns (e.g. RS[0-9]*) to (ref, sha) pairs.

    Plain names must resolve (origin first, then local); unresolvable names are returned in the
    second list so the caller can fail closed. Patterns match remote-tracking and local branches
    and may legitimately match nothing. Branches named in `exclude` (short names) are skipped,
    e.g. the release branch being validated, which must not count as foreign to itself.
    """
    import fnmatch
    excluded = {e for e in exclude if e}
    resolved: dict[str, tuple[str, str]] = {}
    missing: list[str] = []
    all_refs: dict[str, str] | None = None
    for name in names:
        if is_pattern(name):
            if all_refs is None:
                all_refs = repo.refs(["refs/remotes/origin/"] if repo.central_refs else
                                     ["refs/remotes/origin/", "refs/heads/"])
            for ref, sha in sorted(all_refs.items()):
                short = ref.removeprefix("refs/remotes/origin/").removeprefix("refs/heads/")
                if short == "HEAD" or short in excluded or not fnmatch.fnmatchcase(short, name):
                    continue
                if ref.startswith("refs/remotes/origin/") or short not in resolved:
                    resolved[short] = (ref, sha)
            continue
        if name in excluded:
            continue
        ref, sha = repo.resolve_first(ref_candidates(name))
        if sha:
            resolved[name] = (ref, sha)
        else:
            missing.append(name)
    return list(resolved.values()), missing


def _is_short_branch_name(ref: str) -> bool:
    """`test`, `RS19112026`, `feature/x` - not a SHA, full ref, origin/ ref, HEAD or revision expression."""
    return not (SHA_RE.match(ref) or ref.startswith(("refs/", "origin/")) or ref == "HEAD"
                or any(ch in ref for ch in "~^:@{ "))


def ref_candidates(branch: str) -> list[str]:
    """Remote-tracking ref first (authoritative in CI / fresh clones), then local.

    GitRepo.resolve_first drops the local forms when the clone has an origin remote (central_refs)."""
    if branch.startswith(("refs/", "origin/")) or SHA_RE.match(branch):
        return [branch]
    return [f"refs/remotes/origin/{branch}", f"refs/heads/{branch}", branch]


# --------------------------------------------------------------------------- #
# Tamper-evident audit logger
# --------------------------------------------------------------------------- #
class AuditLogger:
    """Hash-chained JSON Lines audit writer.

    Each event carries `prev_hash` and `hash = sha256(prev_hash + canonical(event))`.
    Any edit, deletion or re-ordering of lines breaks the chain and is
    detected by create_audit_report.py.

    required=True  -> failure to persist raises AuditError (fail closed).
    required=False -> failure is reported on stderr, events kept in memory.
    """

    def __init__(self, path: Path | str | None, *, required: bool = False, source: str = "governance") -> None:
        self.path = Path(path) if path else None
        self.required = required
        self.source = source
        self.events: list[dict[str, Any]] = []
        self.failed = False
        self._prev_hash = GENESIS_HASH
        self._sequence = 0
        if self.path and self.path.exists():
            self._resume()

    def _resume(self) -> None:
        try:
            lines = [ln for ln in self.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                last = json.loads(lines[-1])
                self._prev_hash = last["hash"]
                self._sequence = int(last["sequence"])
        except (OSError, ValueError, KeyError) as exc:
            self._handle_failure(f"existing audit file unreadable: {exc}")

    def _handle_failure(self, message: str) -> None:
        self.failed = True
        if self.required:
            raise AuditError(message)
        print(f"[AUDIT WARNING] {message}", file=sys.stderr)

    def log(self, action: str, result: str, *, feature: str | None = None, version: str | None = None,
            approval: dict[str, Any] | None = None, release: str | None = None,
            details: dict[str, Any] | None = None, user: str | None = None) -> dict[str, Any]:
        self._sequence += 1
        event = {
            "sequence": self._sequence,
            "timestamp": iso(utc_now()),
            "user": user or current_actor(),
            "source": self.source,
            "action": action,
            "result": result,
            "release": release,
            "feature": feature,
            "version": version,
            "approval": approval,
            "details": details or {},
            "context": run_context(),
            "prev_hash": self._prev_hash,
        }
        event["hash"] = sha256_text(self._prev_hash + canonical_json(event))
        self._prev_hash = event["hash"]
        self.events.append(event)
        if self.path:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(canonical_json(event) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                self._handle_failure(f"cannot write audit event to {self.path}: {exc}")
        return event


def verify_chain(events: Sequence[dict[str, Any]]) -> list[str]:
    """Return a list of integrity problems for a hash-chained event list."""
    problems = []
    prev = GENESIS_HASH
    for index, event in enumerate(events, start=1):
        body = {k: v for k, v in event.items() if k != "hash"}
        if event.get("prev_hash") != prev:
            problems.append(f"event #{index}: prev_hash mismatch (chain broken / event removed or reordered)")
        expected = sha256_text(body.get("prev_hash", "") + canonical_json(body))
        if event.get("hash") != expected:
            problems.append(f"event #{index}: hash mismatch (event modified)")
        if event.get("sequence") != index:
            problems.append(f"event #{index}: sequence {event.get('sequence')} out of order")
        prev = event.get("hash", "")
    return problems
