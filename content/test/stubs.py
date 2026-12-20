"""Shared test doubles for the unittest packages under content/test.

Imported as a top-level name — ``from stubs import StubDiskPort`` — not a
package-qualified one. The configured command is
``unittest discover -s content/test -t content/test`` with PYTHONPATH=content,
which makes content/test the top-level directory: test modules in subpackages
resolve siblings by bare name, and a qualified form risks colliding with the
stdlib ``test`` package.

This module carries no TestCase, so discovery importing it standalone is
harmless.
"""

from backend.core import engine_deps as d


class StubDiskPort(d.DiskPort):
    """In-memory DiskPort: a contents dict, a write log, and nothing else.

    Single fixture covering the superset of what the three per-package copies
    did — ``_contents`` lookup with a NoSuchFile raise, ``_writes`` tracking,
    and mutating write/delete. Packages that do not need ``_writes`` ignore it.

    Conforms to the DiskPort surface as it stands; no abstract methods are
    added to the port here. ``get_dir_manifest`` keeps the permissive
    ``rel_roots: list[str] | None = None`` default all three copies carried:
    it is strictly more permissive than the port, so it cannot break a caller
    written against the port signature.
    """

    def __init__(self, contents: dict[str, str] | None = None):
        self._contents: dict[str, str] = dict(contents or {})
        self._writes: list[tuple[str, str]] = []

    def get_file_contents(self, tokenized_path: str) -> str:
        if tokenized_path in self._contents:
            return self._contents[tokenized_path]
        raise d.NoSuchFile from FileNotFoundError(f"Mock: {tokenized_path} not found")

    def create_dir(self, tokenized_path: str) -> None:
        pass

    def copy_file(self, from_path: str, to_path: str) -> None:
        pass

    def write_file(self, tokenized_path: str, content: str) -> None:
        self._writes.append((tokenized_path, content))
        self._contents[tokenized_path] = content

    def delete_file(self, tokenized_path: str) -> None:
        self._contents.pop(tokenized_path, None)

    def is_target_clanker_path(self, target_token: str) -> bool:
        return False

    def get_file_paths(self, basepath_token: str, rel_roots: list[str], missing_ok: bool = False) -> set[str]:
        return set()

    def get_dir_manifest(self, basepath_token: str, rel_roots: list[str] | None = None) -> set[str]:
        return set()

    def get_project_directories(self) -> list[str]:
        return []

    def get_project_root(self, repo_name: str) -> str:
        return "/repos/repo"