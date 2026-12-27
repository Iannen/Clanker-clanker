from backend.core import engine_deps as d
from backend.core.engine_deps import DiffReport, PreflightReport, RepoStatus
from backend.tooling import tool_registry


SIMPLE_TOOL = tool_registry.REPO_LIST

TREE_TOOLS = (
    tool_registry.SHOW,
    tool_registry.SECTION_EDIT,
    tool_registry.REPO_LIST,
    tool_registry.REPO_MANIFEST,
    tool_registry.RUN_TESTS,
    tool_registry.GIT_STATUS,
    tool_registry.GIT_DIFF,
    tool_registry.GIT_BRANCHES,
    tool_registry.GIT_CAN_MERGE,
    tool_registry.GIT_CAN_REBASE,
)

NO_CONTEXT_TOOLS = (
    tool_registry.SHOW,
    tool_registry.REPO_LIST,
    tool_registry.REPO_MANIFEST,
    tool_registry.RUN_TESTS,
    tool_registry.GIT_STATUS,
    tool_registry.GIT_DIFF,
    tool_registry.GIT_BRANCHES,
    tool_registry.GIT_CAN_MERGE,
    tool_registry.GIT_CAN_REBASE,
)


class StubDiskPort(d.DiskPort):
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


class _StubChannel:
    def __init__(self, payload=None):
        self.calls: list[tuple[str, dict]] = []
        self._payload = payload if payload is not None else "a reading"

    def call_tool(self, name: str, arguments: dict | None = None):
        self.calls.append((name, arguments or {}))
        return self._payload


class _StubHandle:
    def __init__(self, channel):
        self.channel = channel


class _FakeAdapter:
    def get_project_directories(self) -> list[str]:
        return ["alpha", "beta"]

    def get_project_root(self, repo_name: str) -> str:
        return f"/tmp/{repo_name}"


class _FakeReader:
    def __init__(self, *args, **kwargs):
        self.root = args[0] if args else kwargs.get("repo")
        self.calls: list[tuple[str, tuple, dict]] = []

    def _record(self, method, *args, **kwargs):
        self.calls.append((method, args, kwargs))

    def status(self):
        self._record("status")
        return RepoStatus(
            current_branch="dev",
            is_dirty=True,
            has_main=True,
            has_dev=True,
            main_sha="a" * 40,
            dev_sha="b" * 40,
            dev_ahead=2,
            dev_behind=1,
            changed_files=("a.txt", "b.txt"),
            untracked_files=("c.txt",),
            in_progress_op=None,
        )

    def diff(self, base, target, include_patch=False):
        self._record("diff", base, target, include_patch=include_patch)
        patch = "line one\nline two" if include_patch else None
        return DiffReport(base=base, target=target, files=("a.txt",), patch=patch)

    def list_branches(self, prefix=None):
        self._record("list_branches", prefix)
        return ("dev", "dev/feature") if prefix == "dev" else ("main", "dev")

    def can_merge(self, child, parent):
        self._record("can_merge", child, parent)
        return PreflightReport(
            can_apply=True,
            conflicting_files=("a.txt",),
            overlapping_files=("a.txt",),
        )

    def can_rebase(self, child, parent):
        self._record("can_rebase", child, parent)
        return PreflightReport(
            can_apply=True,
            hint="rebase conflict prediction was not attempted",
        )