"""GitCliReader: the read-side implementation of GitReadPort.

Every invocation is an argv list with shell=False, cwd pinned to the repository
root, and a bounded timeout. RunTests sets a shell=True precedent for the
test command and this module deliberately does not follow it: that command is
config-supplied, whereas git arguments become model-supplied the moment a tool
call exists, and a shell would make either one a command-injection path.

Two further defenses on refs:
  - a syntactic check before any subprocess call, rejecting anything outside a
    conservative character set and anything beginning with '-'
  - resolution to a commit SHA via rev-parse --verify, so downstream arguments
    are hexadecimal and cannot be reinterpreted as options

The permitted character set is the contract. '~' and '^' are outside it on
purpose: rev-syntax suffixes reach the ref parser rather than stopping at the
argv boundary, and widening the pattern would weaken a guard whose whole job is
to keep model-supplied strings out of git's own parsing. Callers that hold a
SHA — which every real caller will, since refs are resolved before comparison —
are unaffected.
"""

import os
import re
import subprocess
from pathlib import Path

from backend.core.engine_deps import DiffReport, GitOpsError, GitReadPort, PreflightReport, RepoStatus

GIT_TIMEOUT_SECONDS = 20

# Deliberately narrow. Anything a model might produce — shell metacharacters,
# tildes, carets, colons, control bytes — fails here rather than reaching git.
_REF_PATTERN = re.compile(r"^[A-Za-z0-9._/-]+$")

# Files inside the git directory whose presence means an operation is mid-flight.
_IN_PROGRESS_FILES = {
    "MERGE_HEAD": "merge",
    "REBASE_HEAD": "rebase",
    "CHERRY_PICK_HEAD": "cherry-pick",
    "BISECT_LOG": "bisect",
}
# Directories rather than files: an interrupted rebase leaves one of these.
_IN_PROGRESS_DIRS = ("rebase-merge", "rebase-apply")

# merge-tree --write-tree landed in git 2.38.
_MERGE_TREE_MIN_VERSION = (2, 38)

_REBASE_DECLINE_HINT = (
    "rebase conflict prediction was not attempted: merge-tree simulates a merge, "
    "while a rebase replays commits individually, so a merge can be clean while "
    "its rebase conflicts and vice versa"
)


class GitCliReader(GitReadPort):
    """Reads repository state through the git CLI.

    Constructed per operation from an already-validated repository path; this
    class is responsible for reading, not for deciding the path is legitimate.
    """

    def __init__(self, repo: Path, timeout: int = GIT_TIMEOUT_SECONDS) -> None:
        self.repo = Path(repo)
        self.timeout = timeout
        env = dict(os.environ)
        # Reads only. Optional locks let `git status` take index.lock, which
        # would collide with a concurrent request's write under
        # ThreadingHTTPServer for no benefit to a reader.
        env.setdefault("GIT_OPTIONAL_LOCKS", "0")
        self._env = env

    # ── subprocess boundary ────────────────────────────────────────────

    def _run(self, args: list[str], allow_fail: bool = False) -> subprocess.CompletedProcess:
        try:
            process = subprocess.run(
                list(args),
                cwd=str(self.repo),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                env=self._env,
                shell=False,
            )
        except FileNotFoundError as ex:
            raise GitOpsError("the git executable is not available on this system") from ex
        except subprocess.TimeoutExpired as ex:
            raise GitOpsError(f"git {' '.join(args)} timed out after {self.timeout} seconds") from ex
        except OSError as ex:
            raise GitOpsError(f"git {' '.join(args)} could not be run: {ex}") from ex

        if process.returncode != 0 and not allow_fail:
            detail = (process.stderr or process.stdout or "").strip()
            raise GitOpsError(f"git {' '.join(args)} failed: {detail or 'no output'}")
        return process

    def _validate_ref(self, ref: str) -> str:
        candidate = (ref or "").strip()
        if not candidate:
            raise GitOpsError("empty git ref")
        if candidate.startswith("-"):
            raise GitOpsError(f"ref '{candidate}' begins with '-' and would be parsed as an option")
        if not _REF_PATTERN.match(candidate):
            raise GitOpsError(
                f"ref '{candidate}' contains characters outside the permitted set "
                f"({_REF_PATTERN.pattern})"
            )
        return candidate

    def _resolve_sha(self, ref: str) -> str:
        validated = self._validate_ref(ref)
        process = self._run(
            ["git", "rev-parse", "--verify", "--quiet", f"{validated}^{{commit}}"],
            allow_fail=True,
        )
        sha = process.stdout.strip()
        if process.returncode != 0 or not sha:
            raise GitOpsError(f"ref '{validated}' does not resolve to a commit")
        return sha

    # ── git directory ──────────────────────────────────────────────────

    def _git_dir(self) -> Path | None:
        """Resolve the git directory, or None if this is not a repository.

        Resolved rather than assumed to be <repo>/.git: in a linked worktree or
        a submodule that path is a file, not a directory.
        """
        process = self._run(["git", "rev-parse", "--absolute-git-dir"], allow_fail=True)
        resolved = process.stdout.strip()
        if process.returncode == 0 and resolved:
            candidate = Path(resolved)
            if not candidate.is_absolute():
                candidate = self.repo / candidate
            if candidate.is_dir():
                return candidate
        dot_git = self.repo / ".git"
        return dot_git if dot_git.is_dir() else None

    # ── ref and branch helpers ─────────────────────────────────────────

    def _has_commits(self) -> bool:
        process = self._run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], allow_fail=True)
        return process.returncode == 0

    def _current_branch(self) -> str | None:
        process = self._run(["git", "symbolic-ref", "--quiet", "--short", "HEAD"], allow_fail=True)
        if process.returncode != 0:
            return None
        return process.stdout.strip() or None

    def _has_local_branch(self, name: str) -> bool:
        # Local branches only. Remote-tracking refs are out of scope and the
        # has_main / has_dev field names do not distinguish them anyway.
        process = self._run(
            ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"],
            allow_fail=True,
        )
        return process.returncode == 0

    def _local_branch_sha(self, name: str) -> str | None:
        process = self._run(
            ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{name}^{{commit}}"],
            allow_fail=True,
        )
        sha = process.stdout.strip()
        if process.returncode != 0 or not sha:
            return None
        return sha

    # ── porcelain parsing ──────────────────────────────────────────────

    @staticmethod
    def _parse_status_z(raw: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Split NUL-separated porcelain output into changed and untracked paths.

        -z is what keeps non-ASCII and control-character filenames raw; without
        it git quotes them, and the quoted form is not the path.
        """
        fields = raw.split("\0")
        changed: list[str] = []
        untracked: list[str] = []
        index = 0
        while index < len(fields):
            entry = fields[index]
            index += 1
            if not entry:
                continue
            status = entry[:2]
            path = entry[3:]
            if status[0] in "RC" or status[1] in "RC":
                # Rename and copy entries carry the original path as the next
                # NUL-separated field; skipping it would report it as a path.
                if index < len(fields):
                    index += 1
            if status == "??":
                untracked.append(path)
            elif status != "  ":
                changed.append(path)
        return tuple(changed), tuple(untracked)

    def _porcelain(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        process = self._run(
            ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
            allow_fail=True,
        )
        if process.returncode != 0:
            return (), ()
        return self._parse_status_z(process.stdout)

    def _in_progress_op(self) -> str | None:
        git_dir = self._git_dir()
        if git_dir is None:
            return None
        for marker, op in _IN_PROGRESS_FILES.items():
            if (git_dir / marker).exists():
                return op
        for directory in _IN_PROGRESS_DIRS:
            if (git_dir / directory).is_dir():
                return "rebase"
        return None

    # ── merge-tree availability ────────────────────────────────────────

    def _merge_tree_supported(self) -> bool:
        process = self._run(["git", "--version"], allow_fail=True)
        if process.returncode != 0:
            return False
        match = re.search(r"(\d+)\.(\d+)", process.stdout)
        if not match:
            return False
        major, minor = int(match.group(1)), int(match.group(2))
        if major > _MERGE_TREE_MIN_VERSION[0]:
            return True
        if major < _MERGE_TREE_MIN_VERSION[0]:
            return False
        return minor >= _MERGE_TREE_MIN_VERSION[1]

    def _merge_tree_conflicts(self, side_a: str, side_b: str) -> tuple[tuple[str, ...], str | None]:
        process = self._run(
            ["git", "merge-tree", "--write-tree", "--name-only", side_a, side_b],
            allow_fail=True,
        )
        if process.returncode == 0:
            return (), None
        if process.returncode != 1:
            # Only 0 and 1 are meaningful: 1 means conflicts were reported. A
            # larger code, or a negative one from a signal-killed process, means
            # the simulation did not run and must not be parsed as a conflict
            # list — an unparsed conflict list reads as "clean".
            detail = (process.stderr or process.stdout or "").strip()
            return (), f"conflicts were not simulated: git merge-tree exited {process.returncode}: {detail}"

        # Exit 1 means conflicts were reported. The first line is the written
        # tree oid; the remaining lines are the conflicted file names.
        lines = [line.strip() for line in process.stdout.splitlines() if line.strip()]
        paths = tuple(lines[1:])
        if not paths:
            return (), "conflicts were reported by git merge-tree but the conflicted file names could not be parsed from its output"
        return paths, None

    # ── GitReadPort ────────────────────────────────────────────────────

    def status(self) -> RepoStatus:
        git_dir = self._git_dir()
        if git_dir is None:
            raise GitOpsError(f"'{self.repo}' is not a git repository")

        changed, untracked = self._porcelain()

        if not self._has_commits():
            # initialize_workspace only creates directories and copies
            # templates, so a freshly clankerized repository has no commits at
            # all and every rev-parse against a commit fails. Report a coherent
            # value rather than raising. symbolic-ref reads the ref rather than
            # the object database, so it succeeds on an unborn HEAD and the
            # branch name is available here too: an unborn HEAD names a branch,
            # a detached HEAD does not. What differs from the reading below is
            # has_main / has_dev / the shas / the counts, none of which can be
            # computed without commits.
            return RepoStatus(
                current_branch=self._current_branch(),
                is_dirty=bool(changed),
                has_main=False,
                has_dev=False,
                main_sha=None,
                dev_sha=None,
                dev_ahead=0,
                dev_behind=0,
                changed_files=changed,
                untracked_files=untracked,
                in_progress_op=self._in_progress_op(),
            )

        has_main = self._has_local_branch("main")
        has_dev = self._has_local_branch("dev")
        dev_ahead = 0
        dev_behind = 0
        if has_main and has_dev:
            process = self._run(["git", "rev-list", "--count", "--left-right", "main...dev"], allow_fail=True)
            counts = process.stdout.split()
            if process.returncode == 0 and len(counts) >= 2:
                try:
                    dev_behind = int(counts[0])
                    dev_ahead = int(counts[1])
                except ValueError:
                    dev_ahead = 0
                    dev_behind = 0

        return RepoStatus(
            current_branch=self._current_branch(),
            # Tracked changes only. Untracked files are reported separately, so
            # folding them in here would make the untracked-only state
            # indistinguishable from the dirty one.
            is_dirty=bool(changed),
            has_main=has_main,
            has_dev=has_dev,
            main_sha=self._local_branch_sha("main") if has_main else None,
            dev_sha=self._local_branch_sha("dev") if has_dev else None,
            dev_ahead=dev_ahead,
            dev_behind=dev_behind,
            changed_files=changed,
            untracked_files=untracked,
            in_progress_op=self._in_progress_op(),
        )

    def diff(self, base: str, target: str, include_patch: bool = False) -> DiffReport:
        base_sha = self._resolve_sha(base)
        target_sha = self._resolve_sha(target)
        process = self._run(["git", "diff", "--name-only", base_sha, target_sha])
        files = tuple(line for line in process.stdout.splitlines() if line.strip())
        patch = None
        if include_patch:
            patch = self._run(["git", "diff", "--no-color", base_sha, target_sha]).stdout
        return DiffReport(base=base, target=target, files=files, patch=patch)

    def list_branches(self, prefix: str | None = None) -> tuple[str, ...]:
        if prefix is not None:
            # A filter is matched against ref names, so it carries the same
            # injection surface as any other ref-shaped argument.
            self._validate_ref(prefix)
        process = self._run(
            ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/"],
            allow_fail=True,
        )
        names = tuple(name for name in process.stdout.splitlines() if name.strip())
        if prefix:
            names = tuple(name for name in names if name.startswith(prefix))
        return names

    def can_merge(self, child: str, parent: str) -> PreflightReport:
        try:
            child_sha = self._resolve_sha(child)
            parent_sha = self._resolve_sha(parent)
        except GitOpsError as ex:
            return PreflightReport(
                can_apply=True,
                hint=f"preflight approximated: {ex}",
            )

        merge_base = self._run(["git", "merge-base", parent_sha, child_sha], allow_fail=True)
        base_sha = merge_base.stdout.strip()
        if merge_base.returncode != 0 or not base_sha:
            return PreflightReport(
                can_apply=True,
                hint=(
                    "preflight approximated: the two refs share no merge base, so "
                    "overlap could not be computed"
                ),
            )

        ours = self._changed_since(base_sha, parent_sha)
        theirs = self._changed_since(base_sha, child_sha)
        overlapping = tuple(sorted(set(ours) & set(theirs)))

        if not self._merge_tree_supported():
            return PreflightReport(
                can_apply=True,
                overlapping_files=overlapping,
                hint=(
                    "overlap was computed but conflicts were not simulated: "
                    "merge-tree --write-tree requires git >= 2.38 and is unavailable here"
                ),
            )

        conflicting, hint = self._merge_tree_conflicts(parent_sha, child_sha)
        return PreflightReport(
            can_apply=True,
            conflicting_files=conflicting,
            overlapping_files=overlapping,
            hint=hint,
        )

    def _changed_since(self, base_sha: str, target_sha: str) -> tuple[str, ...]:
        process = self._run(["git", "diff", "--name-only", base_sha, target_sha], allow_fail=True)
        if process.returncode != 0:
            return ()
        return tuple(line for line in process.stdout.splitlines() if line.strip())

    def can_rebase(self, child: str, parent: str) -> PreflightReport:
        # Declined rather than approximated. merge-tree simulates a single
        # merge; a rebase replays commits individually, so merge-derived
        # answers would mislead any confirmation gate that trusts them.
        return PreflightReport(can_apply=True, hint=_REBASE_DECLINE_HINT)