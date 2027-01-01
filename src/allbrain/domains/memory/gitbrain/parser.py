from __future__ import annotations

import contextlib
import contextvars
import hashlib
import os
import re
import signal
import subprocess
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from allbrain.config import canonicalize_project_path
from allbrain.security.redaction import sanitize_text

GIT_COMMAND_TIMEOUT_SECONDS = 10
GIT_PYTHON_PROBE_TIMEOUT_SECONDS = 3
_GIT_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("allbrain_git_deadline", default=None)


class _GitImportProbeError(Exception):
    """Raised by the git process runner while GitPython has not been imported yet."""


_GIT_PROCESS_ERROR: type[Exception] = _GitImportProbeError
_GIT_PROCESS_TIMEOUT: type[Exception] = _GitImportProbeError


def _windows_job(process: subprocess.Popen[bytes]) -> tuple[Any, Any] | None:
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = None
    job = None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        process_handle = int(process._handle)
        job = kernel32.CreateJobObjectW(None, None)
        if job and kernel32.AssignProcessToJobObject(job, process_handle):
            return kernel32, job
    except Exception:
        pass
    if job and kernel32 is not None:
        kernel32.CloseHandle(job)
    return None


def _end_process_tree(process: subprocess.Popen[bytes], job: tuple[Any, Any] | None) -> None:
    if job is not None and job[0].TerminateJobObject(job[1], 1):
        return
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    with contextlib.suppress(OSError):
        process.kill()


def _strip_one_line_end(data: bytes) -> bytes:
    if data.endswith(b"\r\n"):
        return data[:-2]
    if data.endswith(b"\n"):
        return data[:-1]
    return data


def _run_git_process(
    argv: list[str],
    *,
    cwd: str | None,
    env: dict[str, str],
    timeout: float | None = None,
) -> subprocess.CompletedProcess[bytes]:
    effective_timeout = GIT_COMMAND_TIMEOUT_SECONDS if timeout is None else timeout
    deadline = _GIT_DEADLINE.get()
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _GIT_PROCESS_TIMEOUT(argv, f"timeout after {effective_timeout:g} seconds", None)
        effective_timeout = min(effective_timeout, remaining)
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        process = subprocess.Popen(  # noqa: S603
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **kwargs,
        )
    except OSError as exc:
        raise _GIT_PROCESS_ERROR(argv, 127, str(exc)) from exc
    job = _windows_job(process)
    try:
        try:
            stdout, stderr = process.communicate(timeout=effective_timeout)
        except subprocess.TimeoutExpired as exc:
            stderr = exc.stderr
            _end_process_tree(process, job)
            with contextlib.suppress(subprocess.TimeoutExpired):
                stdout, stderr = process.communicate(timeout=1)
            raise _GIT_PROCESS_TIMEOUT(argv, f"timeout after {effective_timeout:g} seconds", stderr) from exc
        except BaseException:
            _end_process_tree(process, job)
            raise
    finally:
        if job is not None:
            job[0].CloseHandle(job[1])
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def _git_executable_for_import() -> str:
    return os.environ.get("GIT_PYTHON_GIT_EXECUTABLE") or "git"


def _git_answers_for_import() -> bool:
    try:
        completed = _run_git_process(
            [_git_executable_for_import(), "version"],
            cwd=None,
            env=dict(os.environ),
            timeout=GIT_PYTHON_PROBE_TIMEOUT_SECONDS,
        )
    except Exception:
        return False
    return completed.returncode == 0


def _missing_git_executable() -> str:
    candidate = Path(__file__).resolve().with_name("_allbrain_git_unavailable_")
    while candidate.exists():
        candidate = candidate.with_name(f"{candidate.name}_")
    return str(candidate)


@contextlib.contextmanager
def _gitpython_import_environment(git_answers: bool) -> Iterator[None]:
    """Point GitPython away from a hanging or missing git only while it is imported."""
    saved = {key: os.environ.get(key) for key in ("GIT_PYTHON_GIT_EXECUTABLE", "GIT_PYTHON_REFRESH")}
    try:
        if git_answers:
            if saved["GIT_PYTHON_REFRESH"] is None:
                os.environ["GIT_PYTHON_REFRESH"] = "quiet"
        else:
            os.environ["GIT_PYTHON_GIT_EXECUTABLE"] = _missing_git_executable()
            os.environ["GIT_PYTHON_REFRESH"] = "quiet"
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


with _gitpython_import_environment(_git_answers_for_import()):
    from git import InvalidGitRepositoryError, NoSuchPathError, Repo  # noqa: E402
    from git.exc import GitCommandError  # noqa: E402


class GitCommandTimeoutError(GitCommandError):
    """A git command exceeded its limit or the shared time budget was spent."""


_GIT_PROCESS_ERROR = GitCommandError
_GIT_PROCESS_TIMEOUT = GitCommandTimeoutError


@contextlib.contextmanager
def git_time_budget(seconds: float | None = None) -> Iterator[None]:
    total = GIT_COMMAND_TIMEOUT_SECONDS if seconds is None else seconds
    deadline = time.monotonic() + total
    current = _GIT_DEADLINE.get()
    if current is not None:
        deadline = min(current, deadline)
    token = _GIT_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _GIT_DEADLINE.reset(token)


def fingerprint_is_complete(fingerprint: Any) -> bool:
    """Old fingerprints without the mark count as complete."""
    return not isinstance(fingerprint, dict) or fingerprint.get("complete", True) is not False


def _git_failed_with_status(exc: GitCommandError, status: int) -> bool:
    return isinstance(exc.status, int) and exc.status == status


def _git_version_tuple(env: dict[str, str]) -> tuple[int, int]:
    completed = _run_git_process(["git", "--version"], cwd=None, env=env)
    if completed.returncode != 0:
        raise GitCommandError(["git", "--version"], completed.returncode, completed.stderr)
    match = re.search(r"(\d+)\.(\d+)", completed.stdout.decode("utf-8", errors="replace"))
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


# Environment variables that carry credentials and must be
# stripped before spawning any git subprocess.
_CREDENTIAL_ENV_VARS: frozenset[str] = frozenset(
    {
        "GIT_TOKEN",
        "GIT_ASKPASS",
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AZURE_CLIENT_SECRET",
        "AZURE_CLIENT_ID",
        "GITHUB_TOKEN",
        "GITHUB_PAT",
        "GIT_TERMINAL_PROMPT",
    }
)

_OPEN_KEY_BLOCK_RE = re.compile(r"-----BEGIN (?:[A-Z0-9]+ ){0,3}PRIVATE KEY", re.IGNORECASE)
_CREDENTIAL_RE = re.compile(
    r"(?:_|^)(?:API_KEY|TOKENS?|SECRET|PASSWORD|CREDENTIALS?)(?:_|$)",
    re.IGNORECASE,
)


def _is_credential_var(name: str) -> bool:
    """Check if an env var name looks credential-bearing."""
    if name in _CREDENTIAL_ENV_VARS:
        return True
    return bool(_CREDENTIAL_RE.search(name))


def safe_git_env() -> dict[str, str]:
    """Return a copy of the process environment safe for git subprocesses.

    Credential-carrying env vars are removed, and
    ``GIT_TERMINAL_PROMPT=0`` is forced to prevent interactive auth.
    """
    env = {k: v for k, v in os.environ.items() if not _is_credential_var(k)}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def repo_command_overrides(repo_path: str | Path, env: dict[str, str]) -> dict[str, str]:
    """Return env entries that switch off every filter and hook command the repository configures.

    Git has no wildcard for ``filter.<name>.*``, so the names are read first;
    ``git config`` only prints them and runs nothing. The values travel as
    ``GIT_CONFIG_*`` because ``-c`` cuts a name that contains ``=``.
    """
    argv = ["git", "config", "--null", "--name-only", "--get-regexp", r"^(filter|hook)\."]
    listed = _run_git_process(argv, cwd=str(repo_path), env=env)
    if listed.returncode not in (0, 1):  # 1 means nothing is configured
        raise GitCommandError(argv, listed.returncode, listed.stderr)
    settings: dict[str, str] = {}
    for key in listed.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
        section = key.rpartition(".")[0]
        if section.startswith("filter."):
            settings.update({f"{section}.{name}": "" for name in ("clean", "smudge", "process")})
            settings[f"{section}.required"] = "false"
        elif section.startswith("hook."):
            settings[f"{section}.enabled"] = "false"
    if settings and _git_version_tuple(env) < (2, 31):
        raise GitCommandError(argv, 1, "git 2.31 or newer is needed to switch off this repository's filter commands")
    overrides = {"GIT_CONFIG_COUNT": str(len(settings))}
    for index, (key, value) in enumerate(settings.items()):
        overrides[f"GIT_CONFIG_KEY_{index}"] = key
        overrides[f"GIT_CONFIG_VALUE_{index}"] = value
    return overrides


def _normalize_renamed_path(raw_path: str) -> str:
    """Collapse `git log --numstat` rename syntax to the new path.

    Git emits renames in two shapes; both are collapsed to the destination:
      * ``old/path => new/path``                         (full form)
      * ``dir/{old => new}.ext`` and ``{old => new}.ext`` (brace form)

    Paths contain no ``=>`` unless this is a rename, so the rewrite is safe.
    """
    if " => " not in raw_path:
        return raw_path
    # Brace form first: "dir/{o => n}.ext" -> "dir/n.ext".
    if "{" in raw_path and "}" in raw_path:
        left, brace = raw_path.split("{", 1)
        inner, right = brace.split("}", 1)
        # inner == "old => new"
        _, _, new = inner.partition(" => ")
        return f"{left}{new}{right}"
    # Full form: "old => new".
    return raw_path.rsplit(" => ", 1)[-1]


class GitBrain:
    _MAX_DIFF_CHARS: int = 50 * 1024
    _DIFF_TRUNCATED_MARKER: str = "\n... [diff truncated]"

    def __init__(self, project_path: str | Path):
        self.project_path = canonicalize_project_path(project_path)
        self.repo = self._open_repo()
        self._command_overrides: dict[str, str] | None = None

    def close(self) -> None:
        """Release underlying GitPython repo handles cleanly."""
        if self.repo is not None:
            with contextlib.suppress(Exception):
                self.repo.close()

    def __enter__(self) -> GitBrain:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ---- public API -------------------------------------------------------

    def build_git_context(self, include_diff: bool = True, paths: list[str] | None = None) -> dict[str, Any]:
        """Build the git context dict.

        ``include_diff=False`` omits the (up to 50 KB) raw diff string and reports
        only compact file lists plus ``dirty_count``. ``paths`` restricts status,
        file lists, and the diff to the given repo-relative pathspecs.
        """
        with git_time_budget():
            return self._build_git_context(include_diff=include_diff, paths=paths)

    def _build_git_context(self, include_diff: bool, paths: list[str] | None) -> dict[str, Any]:
        if self.repo is None:
            empty = {**self._empty_context(), "head": None, "dirty_count": 0}
            if not include_diff:
                empty.pop("diff", None)
                empty["diff_truncated"] = False
            return empty

        specs = self._pathspecs(paths)
        with contextlib.suppress(GitCommandError):
            self._load_command_overrides()  # once, before the threads need it
        with ThreadPoolExecutor(max_workers=5) as pool:  # every command starts a process; they do not depend on order
            branch = pool.submit(contextvars.copy_context().run, self._sanitized_branch)
            head = pool.submit(contextvars.copy_context().run, self._short_head)
            status_read = pool.submit(contextvars.copy_context().run, self._sanitized_status, specs)
            recent = pool.submit(contextvars.copy_context().run, self.get_recent_changes)
            diff_read = (
                pool.submit(contextvars.copy_context().run, self._sanitized_diff, specs) if include_diff else None
            )
            files = self._changed_files(specs)
        status, diff = status_read.result(), diff_read.result() if diff_read else ""
        context: dict[str, Any] = {
            "is_repo": True,
            "branch": branch.result(),
            "head": head.result(),
            "status": status,
            "files": files,
            "dirty_count": len(files),
            "recent_changes": recent.result(),
            "normalized": self._normalize(status=status, diff=diff, files=files),
        }
        if include_diff:
            context["diff"] = diff
        else:
            context["diff_truncated"] = False
        return context

    def get_status(self, include_diff: bool = True, paths: list[str] | None = None) -> dict[str, Any]:
        return self.build_git_context(include_diff=include_diff, paths=paths)

    def get_diff(self, paths: list[str] | None = None) -> dict[str, Any]:
        """Return the sanitized staged and unstaged diff, capped at ``_MAX_DIFF_CHARS``."""
        with git_time_budget():
            specs = self._pathspecs(paths)
            if self.repo is None:
                return {"is_repo": False, "diff": "", "diff_truncated": False, "files": []}
            diff = self._sanitized_diff(specs)
            return {
                "is_repo": True,
                "diff": diff,
                "diff_truncated": diff.endswith(self._DIFF_TRUNCATED_MARKER),
                "files": self._changed_files(specs),
            }

    @staticmethod
    def _pathspecs(paths: list[str] | None) -> list[str]:
        """Convert caller paths to literal git pathspecs (no glob/magic expansion)."""
        specs: list[str] = []
        for raw in paths or []:
            cleaned = str(raw).strip().replace("\\", "/")
            if cleaned:
                specs.append(f":(literal){cleaned}")
        return specs

    def _short_head(self) -> str | None:
        try:
            return self._safe_git("rev-parse", "--short", "--verify", "HEAD").strip() or None
        except (GitCommandError, TypeError, ValueError):
            return None

    def get_recent_changes(self, limit: int = 10) -> list[dict[str, str]]:
        with git_time_budget():
            if self.repo is None:
                return []
            # Multi-arg eval is what powers `git log -c … --format`. Use a NUL
            # (%x00) separator so summaries containing tabs/newlines survive.
            # Fields: sha, summary, author name, committer date (strict ISO-8601,
            # matching GitPython's committed_datetime.isoformat()).
            # Going through _safe_git guarantees the config-override sandbox
            # (core.fsmonitor, filter.*, protocol.*) is applied; iter_commits()
            # would bypass it entirely.
            try:
                raw = self._safe_git("log", "--format=%H%x00%s%x00%an%x00%cI", "-n", str(limit))
            except (ValueError, GitCommandError):
                return []
            sep = "\x00"
            changes: list[dict[str, str]] = []
            for line in raw.splitlines():
                if not line:
                    continue
                parts = line.split(sep)
                if len(parts) < 4:
                    continue
                sha, summary, author, committed_at = parts[0], parts[1], parts[2], parts[3]
                changes.append(
                    {
                        "sha": sha,
                        "summary": sanitize_text(summary),
                        "author": sanitize_text(author),
                        "committed_at": committed_at,
                    }
                )
            return changes

    def get_work_summary(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Summarize committed work across every local and remote branch.

        Unlike ``get_recent_changes``, this is time-windowed and walks ``--all``.
        Commit objects are naturally de-duplicated even when reachable from more
        than one branch.
        """
        with git_time_budget():
            return self._get_work_summary(since=since, until=until, limit=limit)

    def _get_work_summary(
        self,
        *,
        since: datetime | None,
        until: datetime | None,
        limit: int,
    ) -> dict[str, Any]:
        empty = {
            "since": since.isoformat() if since else None,
            "until": until.isoformat() if until else None,
            "commit_count": 0,
            "work_commit_count": 0,
            "merge_commit_count": 0,
            "additions": 0,
            "deletions": 0,
            "files_changed": 0,
            "files": [],
            "commits": [],
            "truncated": False,
        }
        if self.repo is None:
            return empty

        # A single sandboxed `git log --all --numstat` walk replaces the
        # GitPython high-level API (iter_commits + commit.stats), both of
        # which spawn unsandboxed git subprocesses that bypass the
        # config-override sandbox. NUL-separated blocks carry: sha, summary,
        # author, committed_at, parent hashes, then one numstat line per file.
        args: list[str] = [
            "log",
            "--all",
            "--numstat",
            "--format=%x00%H%n%s%n%an%n%cI%n%P%n",
            "-n",
            str(limit + 1),
        ]
        if since is not None:
            args.append(f"--since={since.isoformat()}")
        if until is not None:
            args.append(f"--until={until.isoformat()}")
        try:
            raw = self._safe_git(*args)
        except (ValueError, GitCommandError):
            return empty

        parsed = self._parse_log_numstat(raw)
        truncated = len(parsed) > limit
        parsed = parsed[:limit]
        files: set[str] = set()
        additions = deletions = merges = 0
        details: list[dict[str, Any]] = []
        for sha, summary, author, committed_at, is_merge, commit_files, commit_additions, commit_deletions in parsed:
            merges += int(is_merge)
            # Merge diffs repeat work already represented by their parent
            # commits, so aggregate work metrics from non-merge commits only.
            if not is_merge:
                files.update(commit_files)
                additions += commit_additions
                deletions += commit_deletions
            details.append(
                {
                    "sha": sha,
                    "summary": sanitize_text(summary),
                    "author": sanitize_text(author),
                    "committed_at": committed_at,
                    "is_merge": is_merge,
                    "additions": commit_additions,
                    "deletions": commit_deletions,
                    "files_changed": len(commit_files),
                }
            )
        return {
            **empty,
            "commit_count": len(parsed),
            "work_commit_count": len(parsed) - merges,
            "merge_commit_count": merges,
            "additions": additions,
            "deletions": deletions,
            "files_changed": len(files),
            "files": sorted(files),
            "commits": details,
            "truncated": truncated,
        }

    @staticmethod
    def _parse_log_numstat(
        raw: str,
    ) -> list[tuple[str, str, str, str, bool, list[str], int, int]]:
        """Parse output of ``git log --numstat --format=%x00%H%n%s%n%an%n%cI%n%P%n``.

        Each commit block starts with a NUL sentinel followed by five header
        lines (sha, summary, author, committer-date, parents) and then one
        numstat line per changed file: ``<added>\\t<deleted>\\t<path>``.

        Returns a list of tuples in the shape consumed by ``get_work_summary``:
        (sha, summary, author, committed_at, is_merge, files, additions, deletions).
        """
        entries: list[tuple[str, str, str, str, bool, list[str], int, int]] = []
        for block in raw.split("\x00"):
            lines = block.splitlines()
            if len(lines) < 5:
                continue
            sha, summary, author, committed_at = lines[0], lines[1], lines[2], lines[3]
            is_merge = len(lines[4].split()) > 1
            commit_files: list[str] = []
            commit_additions = commit_deletions = 0
            for stat_line in lines[5:]:
                if not stat_line:
                    continue
                # numstat rows: "\t<added>\t<deleted>\t<path>". Use maxsplit=2
                # so paths containing tabs survive intact; only the first
                # two tabs are field separators.
                fields = stat_line.split("\t", 2)
                if len(fields) < 3:
                    continue
                added_raw, deleted_raw, path = fields[0], fields[1], fields[2]
                path = _normalize_renamed_path(path)
                commit_files.append(path)
                if added_raw != "-":
                    commit_additions += int(added_raw)
                if deleted_raw != "-":
                    commit_deletions += int(deleted_raw)
            entries.append(
                (sha, summary, author, committed_at, is_merge, commit_files, commit_additions, commit_deletions)
            )
        return entries

    def build_fingerprint(self) -> dict[str, Any]:
        """Return a content-free Git fingerprint suitable for session attribution."""
        with git_time_budget():
            return self._build_fingerprint()

    def _build_fingerprint(self) -> dict[str, Any]:
        if self.repo is None:
            return {"is_repo": False, "head": None, "branch": None, "files": {}, "complete": True}
        complete = True
        head_known = False
        head: str | None = None
        try:
            head = self._safe_git("rev-parse", "--verify", "--quiet", "HEAD").strip() or None
            head_known = True
        except GitCommandError as exc:
            if _git_failed_with_status(exc, 1):
                head_known = True
            else:
                complete = False
        except (TypeError, ValueError):
            complete = False
        branch, branch_complete = self._read_branch()
        if not branch_complete:
            complete = False
        fingerprints: dict[str, str] | None = None
        if head_known:
            relative_paths, files_complete = self._collect_changed_files(None, include_head=head is not None)
            if files_complete:
                fingerprints = dict(
                    sorted(
                        (relative.replace("\\", "/"), self._fingerprint_marker(relative)) for relative in relative_paths
                    )
                )
            else:
                complete = False
        fingerprint: dict[str, Any] = {"is_repo": True}
        if head_known:
            fingerprint["head"] = head
        if branch_complete:
            fingerprint["branch"] = branch
        if fingerprints is not None:
            fingerprint["files"] = fingerprints
        fingerprint["complete"] = complete
        return fingerprint

    def _fingerprint_marker(self, relative: str) -> str:
        path = Path(self.project_path, relative)
        if path.is_symlink():  # like Git, look at the link itself: it may point at a private file elsewhere
            return hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
        if not path.is_file():
            return "missing"
        digest = hashlib.sha256()
        try:
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            return digest.hexdigest()
        except OSError:
            return "unreadable"

    def changed_paths_between(
        self,
        baseline: dict[str, Any] | None,
        current: dict[str, Any] | None = None,
    ) -> list[dict[str, str]] | None:
        """Compare two fingerprints without storing file contents; None means the comparison was incomplete."""
        with git_time_budget():
            before = baseline or {"files": {}, "head": None}
            after = current or self.build_fingerprint()
            if not _fingerprints_comparable(before, after):
                return None
            before_files = dict(before.get("files") or {})
            after_files = dict(after.get("files") or {})
            paths = set(before_files) | set(after_files)
            committed_paths: set[str] = set()
            before_head = before.get("head")
            after_head = after.get("head")
            if self.repo is not None:
                if before_head and after_head and before_head != after_head:
                    read = self._read_path_list(
                        "diff", "--no-ext-diff", "--no-textconv", "--name-only", before_head, after_head
                    )
                elif before.get("is_repo") is True and before_head is None and after_head:
                    read = self._read_path_list("ls-tree", "-r", "--name-only", after_head)
                else:
                    read = set()
                if read is None:
                    return None
                committed_paths = read
            paths.update(committed_paths)
            tracked_paths = self._tracked_paths()
            if tracked_paths is None:
                return None
            changes: list[dict[str, str]] = []
            for path in sorted(paths):
                old = before_files.get(path)
                new = after_files.get(path)
                if old == new and path not in committed_paths:
                    continue
                kind = _classify_path_change(path, before_files, after_files, committed_paths, tracked_paths)
                if old != new or before_head != after_head:
                    changes.append({"path": path, "change_kind": kind})
            return changes

    def _tracked_paths(self) -> set[str] | None:
        if self.repo is None:
            return set()
        return self._read_path_list("ls-files")

    def _read_path_list(self, *args: str) -> set[str] | None:
        try:
            lines = self._safe_git(*args).splitlines()
        except GitCommandTimeoutError:
            return None
        except GitCommandError:
            return set()
        return {path.strip().replace("\\", "/") for path in lines if path.strip()}

    # ---- env sandbox ------------------------------------------------------

    # Git config overrides that neutralize untrusted-repo RCE vectors.
    # Every git call inside this GitBrain MUST go through _safe_git() so these
    # overrides are applied. Without them, a malicious .git/config can set
    # core.fsmonitor, filter.*.clean, protocol.ext.allow, etc. to execute
    # arbitrary commands on `git status` / `git diff` / `git log`. Filters and
    # hooks with other names are switched off by repo_command_overrides().
    _GIT_CONFIG_OVERRIDES: list[str] = [
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.preloadindex=false",
        "-c",
        "protocol.ext.allow=never",
        "-c",
        "protocol.file.allow=never",
        "-c",
        "filter.lfs.required=false",
        "-c",
        "filter.lfs.smudge=",
        "-c",
        "filter.lfs.clean=",
        "-c",
        "diff.external=",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "log.showSignature=false",
        "-c",
        "core.quotePath=false",  # else names like "şeker.py" come back as octal escapes
    ]

    # Hard env overrides — strip global/system config, block interactive prompts,
    # never contact a remote for missing objects and never write the index.
    _ENV_HARD_OVERRIDES: dict[str, str] = {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_ALLOW_PROTOCOL": "none",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }

    # `git status` would run git inside each submodule under the submodule's own config.
    _IGNORE_SUBMODULE_CHANGES = "--ignore-submodules=dirty"

    def _build_git_env(self) -> dict[str, str]:
        """Build a fresh, credential-safe env dict for git subprocesses.

        Does NOT mutate the global ``os.environ`` — it returns an isolated copy
        (credential-bearing keys stripped, ``GIT_TERMINAL_PROMPT=0``,
        global/system git config disabled). Safe to call from any thread.

        All ``_safe_git()`` calls pass this dict to the subprocess environment
        so the sandbox holds when ``git`` is spawned.
        """
        env = {k: v for k, v in os.environ.items() if not _is_credential_var(k)}
        env.update(self._ENV_HARD_OVERRIDES)
        return env

    def _safe_git(self, *args: str) -> str:
        """Run a git command with config overrides, sandboxed env and a time limit.

        Passes argv directly (no shell) with mandatory ``-c`` overrides that
        neutralize untrusted-repo RCE vectors (fsmonitor, filters, protocols),
        an isolated ``env`` dict (built by ``_build_git_env()``) so the
        spawned git process never mutates the process-wide ``os.environ``, and
        ``GIT_COMMAND_TIMEOUT_SECONDS`` so a hung git cannot block forever.

        Args:
            *args: git subcommand and flags (e.g. ``"status", "--short"``).

        Returns:
            Command stdout as string.

        Raises:
            GitCommandError: if the git command fails or exceeds the time limit.
        """
        if self.repo is None:
            raise GitCommandError(["git"], 128, "repo is not initialized")
        argv: list[str] = ["git", *self._GIT_CONFIG_OVERRIDES, *args]
        inline_env = {**self._build_git_env(), **self._load_command_overrides()}
        env = {**inline_env, "LANGUAGE": "C", "LC_ALL": "C"}
        cwd = self.repo.git._working_dir or self.project_path
        if not os.path.isdir(cwd):
            raise GitCommandError(argv, 128, f"git working directory does not exist: {cwd}")
        completed = _run_git_process(argv, cwd=str(cwd), env=env)
        stdout = _strip_one_line_end(completed.stdout)
        stderr = _strip_one_line_end(completed.stderr)
        if completed.returncode != 0:
            raise GitCommandError(argv, completed.returncode, stderr, stdout)
        return stdout.decode("utf-8", errors="replace")

    def _load_command_overrides(self) -> dict[str, str]:
        if self._command_overrides is None:
            try:
                self._command_overrides = repo_command_overrides(self.project_path, self._build_git_env())
            except (OSError, subprocess.TimeoutExpired) as exc:  # for example git is not installed
                raise GitCommandError(["git", "config"], 127, str(exc)) from exc
        return self._command_overrides

    # ---- low-level git operations (all sanitized) -------------------------

    def _open_repo(self) -> Repo | None:
        try:
            return Repo(self.project_path, search_parent_directories=False)
        except (InvalidGitRepositoryError, NoSuchPathError):
            return None

    def _empty_context(self) -> dict[str, Any]:
        return {
            "is_repo": False,
            "branch": None,
            "status": "",
            "diff": "",
            "files": [],
            "recent_changes": [],
            "normalized": {"intent": "unknown", "risk": "low", "files": []},
        }

    def _read_branch(self) -> tuple[str | None, bool]:
        if self.repo is None:
            return None, True
        try:
            branch = self._safe_git("symbolic-ref", "--quiet", "--short", "HEAD").strip()
            return (sanitize_text(branch) if branch else None), True
        except GitCommandError as exc:
            return None, _git_failed_with_status(exc, 1)
        except (TypeError, ValueError):
            return None, False

    def _sanitized_branch(self) -> str | None:
        branch, _complete = self._read_branch()
        return branch

    def _sanitized_status(self, specs: list[str] | None = None) -> str:
        if self.repo is None:
            return ""
        try:
            raw = self._safe_git(
                "status", "--short", self._IGNORE_SUBMODULE_CHANGES, *(["--", *specs] if specs else [])
            )
            return sanitize_text(raw)
        except GitCommandError:
            return ""

    def _sanitized_diff(self, specs: list[str] | None = None) -> str:
        if self.repo is None:
            return ""
        tail = ["--", *specs] if specs else []
        options = ("diff", "--no-ext-diff", "--no-textconv", self._IGNORE_SUBMODULE_CHANGES)
        try:
            try:
                raw = self._safe_git(*options, "HEAD", *tail)  # staged and unstaged together
            except GitCommandError:  # no commit yet
                raw = self._safe_git(*options, *tail)
            # Mask first: a cut through a secret would hide it from the patterns. Text far behind the cut is not read.
            read = 4 * self._MAX_DIFF_CHARS
            shown = raw if len(raw) <= read else raw[: raw.rfind("\n", 0, read) + 1]
            sanitized = sanitize_text(shown)
            if len(raw) > read:
                sanitized = _OPEN_KEY_BLOCK_RE.split(sanitized, maxsplit=1)[0]  # its end was not read
            if len(raw) > read or len(sanitized) > self._MAX_DIFF_CHARS:
                return f"{sanitized[: self._MAX_DIFF_CHARS]}{self._DIFF_TRUNCATED_MARKER}"
            return sanitized
        except GitCommandError:
            return ""

    def _changed_files(self, specs: list[str] | None = None) -> list[str]:
        files, _complete = self._collect_changed_files(specs)
        return files

    def _collect_changed_files(
        self,
        specs: list[str] | None = None,
        *,
        include_head: bool = True,
    ) -> tuple[list[str], bool]:
        if self.repo is None:
            return [], True
        files: set[str] = set()
        tail = ("--", *specs) if specs else ()
        commands: list[tuple[str, ...]] = [
            ("diff", "--no-ext-diff", "--no-textconv", self._IGNORE_SUBMODULE_CHANGES, "--name-only", *tail),
        ]
        # An unborn HEAD has no commit to diff against; skip that query instead of
        # treating its expected failure as a broken read.
        if include_head:
            commands.append(
                ("diff", "--no-ext-diff", "--no-textconv", self._IGNORE_SUBMODULE_CHANGES, "--name-only", "HEAD", *tail)
            )
        else:
            commands.append(
                (
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    self._IGNORE_SUBMODULE_CHANGES,
                    "--cached",
                    "--name-only",
                    *tail,
                )
            )
        commands.append(("ls-files", "--others", "--exclude-standard", *tail))

        def read(cmd: tuple[str, ...]) -> tuple[list[str], bool]:
            try:
                return self._safe_git(*cmd).splitlines(), True
            except GitCommandError:
                return [], False

        with contextlib.suppress(GitCommandError):
            self._load_command_overrides()  # once, before the threads need it
        complete = True
        with ThreadPoolExecutor(max_workers=len(commands)) as pool:
            futures = [pool.submit(contextvars.copy_context().run, read, cmd) for cmd in commands]
            for future in futures:
                lines, ok = future.result()
                complete = complete and ok
                files.update(line.strip().replace("\\", "/") for line in lines)
        files.discard("")
        return sorted(files), complete

    # ---- context normalisation (no git calls) -----------------------------

    def _normalize(self, *, status: str, diff: str, files: list[str]) -> dict[str, Any]:
        lowered = f"{status}\n{diff}".lower()
        intent = "unknown"
        if "fix" in lowered or "bug" in lowered:
            intent = "fix"
        elif "refactor" in lowered:
            intent = "refactor"
        elif "test" in lowered or any("test" in file.lower() for file in files):
            intent = "test"
        elif "docs" in lowered or any(file.lower().endswith((".md", ".rst")) for file in files):
            intent = "docs"

        risk = "low"
        if len(files) >= 8 or len(diff) > 12000:
            risk = "high"
        elif len(files) >= 3 or len(diff) > 3000:
            risk = "medium"

        return {"intent": intent, "risk": risk, "files": files}


def _fingerprints_comparable(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Both fingerprints are complete and a repository baseline is not compared with a missing repository."""
    if not fingerprint_is_complete(before) or not fingerprint_is_complete(after):
        return False
    return not (before.get("is_repo") is True and after.get("is_repo") is False)


def _classify_path_change(
    path: str,
    before_files: dict[str, str],
    after_files: dict[str, str],
    committed_paths: set[str],
    tracked_paths: set[str],
) -> str:
    """Classify a single changed path between two fingerprints."""
    new = after_files.get(path)
    if path in committed_paths and path not in after_files:
        return "deleted" if (tracked_paths and path not in tracked_paths) else "modified"
    if path not in before_files:
        return "modified" if path in tracked_paths else "added"
    if path not in after_files or new == "missing":
        return "deleted"
    return "modified"
