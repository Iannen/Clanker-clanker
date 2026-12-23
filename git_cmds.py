from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


class GitOpsError(Exception):

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class RepoBusyError(GitOpsError):
    """Another operation is already running on this repository."""


class ConflictError(GitOpsError):
    """Changes could not be combined automatically; no branch was modified."""


@dataclass(frozen=True)
class RepoStatus:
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
    base: str
    target: str
    files: tuple[str, ...]
    patch: str | None = None


@dataclass(frozen=True)
class PreflightReport:
    can_apply: bool
    conflicting_files: tuple[str, ...] = ()
    overlapping_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class OpResult:
    changed: bool
    ref: str | None = None
    summary: str = ""


class GitOpsReadContract(ABC):
    @abstractmethod
    def status(self) -> RepoStatus: ...

    @abstractmethod
    def diff(self, base: str, target: str, include_patch: bool = False) -> DiffReport: ...

    @abstractmethod
    def list_branches(self, prefix: str | None = None) -> tuple[str, ...]: ...

    @abstractmethod
    def can_merge(self, child: str, parent: str) -> PreflightReport: ...

    @abstractmethod
    def can_rebase(self, child: str, parent: str) -> PreflightReport: ...


class GitOpsWriteContract(ABC):
    @abstractmethod
    def fetch(self, prune: bool = False) -> None: ...

    @abstractmethod
    def create_branch(self, name: str, parent: str, namespace: str | None = None) -> str: ...

    @abstractmethod
    def delete_branch(
        self,
        branch: str,
        force: bool = False,
        delete_remote: bool = False,
    ) -> None: ...

    @abstractmethod
    def merge(
        self,
        child: str,
        parent: str,
        delete_child: bool = False,
        delete_remote: bool = False,
    ) -> OpResult: ...

    @abstractmethod
    def rebase(self, child: str, parent: str) -> OpResult: ...