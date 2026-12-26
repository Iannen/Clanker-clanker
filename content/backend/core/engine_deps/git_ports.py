"""Read-side git vocabulary.

Port declarations plus the value types they carry. Import only from
backend.stdlib here: engine_deps is a subpackage of core, so importing any
other backend package from this module invites a cycle.

Style mirrors ports.py — exceptions declared inline, and the raises each
method may produce recorded in a trailing comment.

The write side is not in scope. ConflictError, RepoBusyError, OpResult, and
GitOpsWriteContract stay in the repository-root git_cmds.py until an item
claims them. RepoBusyError will be load-bearing for reads too, because
ThreadingHTTPServer serves requests concurrently and two git invocations on one
repository can collide on index.lock; that handling belongs to the item that
wires a live caller.

Recorded decision: RepoStatus, DiffReport, PreflightReport and GitOpsError
exist in the repository root as well as here, and the two copies are unrelated.
The root copies stay until the write side is claimed, because RepoBusyError
subclasses the root GitOpsError and re-pointing it would touch code this item
did not claim. The two must not be conflated at a call boundary; git_ops.py
imports only this module's definitions. Re-exporting the read-side types from
the root is the likely resolution when that item lands.

Path-valued fields are tuples. A list would invite mutation of a value handed
out to a caller, and a caller that appended to it would silently corrupt any
comparison made against it; the reader returns tuples throughout for that
reason.
"""

from backend.stdlib import ABC, abstractmethod, dataclass


class GitOpsError(Exception):
    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


@dataclass(frozen=True)
class RepoStatus:
    """One reading of a repository's state.

    current_branch is None when HEAD is detached or does not name a symbolic
    ref. A repository with no commits is not one of those cases: symbolic-ref
    reads the ref rather than the object database, so an unborn HEAD still
    reports its branch name. in_progress_op and has_main distinguish the
    no-commits reading from a normal one, since none of the shas or counts can
    be computed without commits. main_sha and dev_sha are None when the
    corresponding branch does not exist, and dev_ahead / dev_behind stay zero
    in that case rather than reporting a count that was never computed.
    """

    current_branch: str | None
    is_dirty: bool
    has_main: bool
    has_dev: bool
    main_sha: str | None
    dev_sha: str | None
    dev_ahead: int
    dev_behind: int
    changed_files: tuple[str, ...] = ()
    untracked_files: tuple[str, ...] = ()
    in_progress_op: str | None = None


@dataclass(frozen=True)
class DiffReport:
    """base and target are the refs as the caller supplied them, not the SHAs
    they resolved to, so a report can be shown to whoever asked for it."""

    base: str
    target: str
    files: tuple[str, ...] = ()
    patch: str | None = None


@dataclass(frozen=True)
class PreflightReport:
    """can_apply is a recommendation, never a guarantee: the read side predicts,
    it does not apply. hint is last and defaults to None so an affirmative
    reading needs no field written out — when hint is set, can_apply=True means
    the prediction was approximated or declined, and the caller must read hint
    before trusting it. An empty conflicting_files alongside a non-empty hint is
    'not simulated', not 'no conflicts'."""

    can_apply: bool
    conflicting_files: tuple[str, ...] = ()
    overlapping_files: tuple[str, ...] = ()
    hint: str | None = None


class GitReadPort(ABC):
    @abstractmethod
    def status(self) -> RepoStatus: ...  # raises: GitOpsError

    @abstractmethod
    def diff(self, base: str, target: str, include_patch: bool = False) -> DiffReport: ...  # raises: GitOpsError

    @abstractmethod
    def list_branches(self, prefix: str | None = None) -> tuple[str, ...]: ...  # raises: GitOpsError

    @abstractmethod
    def can_merge(self, child: str, parent: str) -> PreflightReport: ...  # raises: GitOpsError

    @abstractmethod
    def can_rebase(self, child: str, parent: str) -> PreflightReport: ...  # raises: GitOpsError