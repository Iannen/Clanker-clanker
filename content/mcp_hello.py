"""The clanker MCP server.

Fourteen tools, declared once in ``tool_registry.TOOL_SCHEMAS`` and served through
one list here. ``show`` reads one project-relative file, ``section_edit``
replaces the body of one section of one rendered document, ``doc_edit`` replaces
a rendered document in full, ``create`` / ``update`` / ``delete`` write one file,
and ``get_repos`` lists the repositories the render names. ``repo_manifest`` lists
one repository's paths so a path can be grounded before ``show`` reads it, and
``run_tests`` runs the operator's configured test command. The remaining five —
``git_status``, ``git_diff``, ``git_branches``, ``git_can_merge`` and
``git_can_rebase`` — read git state from one named repository.

The git tools are read side only. They compare refs, list branches and predict
what a merge or rebase would do; no merge, no rebase, no branch and no commit is
created, moved or deleted. That boundary is the reason ``git_ops.GitCliReader``
is the only git surface imported here, and the write contract stays ABC-only.
``run_tests`` is the one tool that runs something, and it is the exception that
proves the rule: the command comes from operator configuration and never from a
model argument, which is why its declaration takes a repository and nothing
else. ``doc_edit`` is destructive in the sense that the document it replaces is
discarded rather than superseded; ``update`` is destructive in the same sense for
a file.

``create``, ``update`` and ``delete`` are the MCP face of the tag shapes of the
same names. They are a port, not a retirement: the tag grammar in
``assistant_message_parser`` still dispatches, so the write side answers on two
routes. What both routes share is ``file_resolution``, which owns the guards, the
tokenization and the refusal sentence, so a model told a path already exists is
told the same thing either way. ``show`` is deliberately not part of that: the
resolver is write-side, and show's catalogue and presence refusals stay inline.

Every one of the fourteen needs somewhere to read from, so the module gains a
bound disk adapter. It is bound by ``build_server`` / ``build_dispatch`` /
``build_channel_handle`` when the caller passes one — ``clank-server.py`` hands
in the adapter it built in ``main()``. With nothing bound there is no tree, so
no tool can produce a reading: every call refuses rather than falling back to
the asset root or the projects root, ``active_tools`` returns nothing, and
``clank-server._start_mcp_server`` returns no handle at all so the box body is
sent unmodified. A call reaching the channel with no adapter bound is still
answered by the refusal inside the tool, which is what happens over the
streamable-http endpoint if the process was started without a tree.

The git readers, ``repo_manifest`` and ``run_tests`` return a plain string, and
refusals from them do too. A formatted string passes through
``MCPClient.as_tool_content`` untouched; a dict would arrive as JSON, and a
refusal rendered as JSON is harder to read than the same words as prose.
``show``, ``section_edit``, ``doc_edit`` and the three writes keep their dict
payloads — they predate this change, and the model reads either shape from them.

No absolute filesystem path reaches the model from any of them. ``show``, the
three writes and the git tools name a repository and a project-relative path,
and ``run_tests`` names the command and the exit code without echoing the
directory it ran in, which is a filesystem fact about the host rather than
something the model can act on. The tokenized path the resolver returns is an
internal value; it is not echoed into a result.

``section_edit``, ``doc_edit`` and the three writes differ from ``show`` in what
they are given. A path is something the model can supply, so ``show`` takes it as
an argument; which document ``doc_name`` names, and where it sits, is a fact
about the render, so neither takes a repository or path argument and both resolve
from the request context the channel publishes. The three writes take a path, but
their catalogue is a fact about the render, so they resolve against the same
context. A call that arrives with no context bound — the streamable-http
endpoint carries none — is refused with a stated reason rather than guessed at.
Neither ``repo_manifest`` nor ``run_tests`` sets ``requires_context``: both read
the tree, and discovery being unusable over streamable-http would be the worse
outcome.

The repository argument is model-supplied everywhere a repository is needed, and
grounded the same way everywhere: ``get_repos`` reads it from the adapter, and
the rest resolve it through the adapter's own membership guard, so the accepted
set cannot drift from the projects the render names. A refusal names the
repository that was asked for and lists the ones that exist.

The formatting here is deliberately duplicated rather than shared with
``render_service.py``. The two routes format independently — one renders a
harness reply from parsed tag nodes, this one answers a tool call — and the tag
route is retired rather than merged into, so there is no shared consumer to
factor into. Carrying the same reading matters, though, because the two must not
disagree about what the data means. In particular an empty ``conflicting_files``
beside a non-empty hint means conflicts were never simulated and must never be
phrased as clean, and ``can_rebase`` declines on every call and must surface its
hint.

Output is capped where a reading can be arbitrarily long: 60 listed paths, 400
patch lines and 400 lines of test output, with truncation stated in the output
rather than applied silently. An uncapped ``git_diff`` patch or an uncapped test
run is a context blow-up, not a useful answer.

Three surfaces, all built from the same tool list:

- streamable-http, started by ``clank-server.py`` for external MCP clients and
  selectable here with ``--http``;
- an in-process channel (``InProcessChannel``), which is what the proxy uses to
  execute a call. It dispatches through ``build_dispatch`` and so needs no HTTP
  round trip and no running server;
- stdio, the default here, so ``python mcp_hello.py`` is a manual check: a
  client writes JSON-RPC ``tools/list`` and ``tools/call`` to stdin and reads
  the replies on stdout.

The stdio and ``--http`` routes bind no adapter, because wiring a tree needs
``--projects-root`` and friends that the manual path does not have. They
therefore advertise no tool. ``python mcp_hello.py`` still answers
``tools/list`` and reports the empty set rather than failing.

python-mcp is imported inside ``build_server`` and nowhere at module scope, so
this module stays importable when the library is absent — the dispatch table
and the in-process channel cost nothing.

The two halves are built separately for that reason. ``start_streamable_http``
needs the library and a bindable port; ``build_channel_handle`` needs neither,
and is what the caller falls back to when the endpoint cannot start. A missing
library therefore costs the MCP endpoint, not the proxy's ability to run the
tool.

``build_server`` registers via ``server.tool()``, which derives the wire
schema from the function signature. ``TOOL_SCHEMAS`` is hand-written. Nothing
here reconciles them; the tests assert the two agree. The three write tools are
additionally named ``create``, ``update`` and ``delete`` to match their declared
names, because registration records the function's ``__name__``.

``SERVER_NAME`` and this module's own name are misnomers for a server carrying
fourteen tools rather than a hello-world probe. Cosmetic, and deliberately left
alone: renaming either touches every importer, and nothing here depends on the
names being accurate.
"""

from __future__ import annotations

import argparse
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from backend.core.engine_deps import GitOpsError
from backend.executor.git_ops import GitCliReader
from backend.tooling import document_resolution
from backend.tooling import file_resolution
from backend.tooling import request_context
from backend.tooling.file_resolution import containment_refusal as _containment_refusal
from backend.tooling.tool_registry import (
    CREATE,
    DELETE,
    DOC_EDIT,
    GIT_BRANCHES,
    GIT_CAN_MERGE,
    GIT_CAN_REBASE,
    GIT_DIFF,
    GIT_STATUS,
    REPO_LIST,
    REPO_MANIFEST,
    RUN_TESTS,
    SECTION_EDIT,
    SHOW,
    UPDATE,
)

if TYPE_CHECKING:  # typing only: keeps the module importable when the backend is absent
    from backend.core import entities as e
    from backend.core.engine_deps import DiskPort

SERVER_NAME = "clanker-hello"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8788
DEFAULT_HTTP_PATH = "/mcp"
_STARTUP_GRACE_SECONDS = 5.0
_STOP_GRACE_SECONDS = 5.0

MAX_LISTED_FILES = 60
MAX_PATCH_LINES = 400

TEST_TIMEOUT_SECONDS = 10

MANIFEST_EXCLUDED_DIRS = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
)
MANIFEST_EXCLUDED_SUFFIXES = frozenset({".pyc"})

NO_ENDPOINT = None

_NO_CONTEXT = (
    "no render context is bound to this call, so doc_name cannot be "
    "resolved to a document"
)

_MANIFEST_SHOW_ASYMMETRY = (
    "note: the exclusion set above governs this listing only. `show` applies no "
    "exclusion of its own, so a path filtered out here can still be read by "
    "naming it"
)


def bind_disk_adapter(adapter: "DiskPort | None") -> None:
    """Bind the adapter the tools read and write through. None unbinds it."""
    global _DISK_ADAPTER
    _DISK_ADAPTER = adapter


def get_disk_adapter() -> "DiskPort | None":
    return _DISK_ADAPTER


def _failure(
    message: str,
    path: str | None = None,
) -> dict[str, Any]:
    """A stated per-call failure, as a dict. Used by ``show``, the document tools and the three writes."""
    payload: dict[str, Any] = {"status": "error", "error": message}
    if path is not None:
        payload["path"] = path
    return payload


def _path_string(path: Any) -> str:
    """The path or repository as the caller supplied it, for echoing in a failure."""
    return path if isinstance(path, str) else ""


def _no_adapter_message() -> str:
    return (
        "no disk adapter is bound to the tool channel, so there is no "
        "tree to read from"
    )


def _refusal(message: str, repo_name: Any) -> str:
    """A git tool's refusal, as prose naming the repository it was about."""
    return (
        f"{message} (repo_name: {_path_string(repo_name) or '(missing)'})"
    )


def _git_failure(ex: GitOpsError, repo_name: Any) -> str:
    """A raised ``GitOpsError`` as prose, carrying both halves of it."""
    hint = getattr(ex, "hint", None)
    return _refusal(
        f"{ex.message}" + (f" — note: {hint}" if hint else ""), repo_name
    )


def _resolve_repo_root(repo_name: Any) -> tuple[Path | None, str | None]:
    """``repo_name`` to a repository path, or the refusal that says why not."""
    adapter = _DISK_ADAPTER
    if adapter is None:
        return None, _refusal(_no_adapter_message(), repo_name)

    if not isinstance(repo_name, str) or not repo_name.strip():
        return None, _refusal(
            "repo_name is required and must be a non-empty string naming one "
            "of the projects the render named",
            repo_name,
        )

    name = repo_name.strip()
    try:
        directories = adapter.get_project_directories()
    except Exception as ex:
        return None, _refusal(
            f"the project list could not be read: {type(ex).__name__}: {ex}", name
        )

    if name not in directories:
        known = ", ".join(sorted(directories)) or "(none)"
        return None, _refusal(
            f"repository '{name}' is not a project of this channel; known "
            f"repositories: {known}",
            name,
        )

    try:
        return Path(adapter.get_project_root(name)), None
    except Exception as ex:
        return None, _refusal(
            f"the directory of repository '{name}' could not be resolved: "
            f"{type(ex).__name__}: {ex}",
            name,
        )


def _reader(root: Path) -> GitCliReader:
    """A reader for one already-validated repository, built per call."""
    return GitCliReader(root)


def _require_ref(name: str, value: Any, repo_name: Any) -> str | None:
    """Why a ref argument may not be used, or None if it may be."""
    if not isinstance(value, str) or not value.strip():
        return _refusal(
            f"{name} is required and must be a non-empty ref naming a commit in "
            f"'{_path_string(repo_name)}'",
            repo_name,
        )
    return None


def _list_or_none(items: tuple[str, ...] | list[str], cap: int = MAX_LISTED_FILES) -> list[str]:
    """Render a path list, saying so when it was capped."""
    listed = list(items[:cap])
    if len(items) > cap:
        listed.append(f"… and {len(items) - cap} more")
    return listed


def _format_paths(label: str, items: tuple[str, ...]) -> str:
    return f"{label}: {', '.join(_list_or_none(items))}" if items else f"{label}: (none)"


def _format_repos(entries: list[str]) -> str:
    lines = ["<get_repos>"]
    lines.append("repositories:")
    lines.extend(entries if entries else ["  (none) — the projects root holds no directories"])
    lines.append("</get_repos>")
    return "\n".join(lines)


def _format_repo_entry(name: str, status) -> str:
    """One repository's line in ``get_repos``, carrying more than the branch."""
    branch = status.current_branch if status.current_branch else "(detached head)"
    parts = [f"branch: {branch}", f"dirty: {'yes' if status.is_dirty else 'no'}"]
    if status.has_main and status.has_dev:
        parts.append(f"dev_ahead: {status.dev_ahead}")
        parts.append(f"dev_behind: {status.dev_behind}")
    parts.append(
        f"in_progress_op: {status.in_progress_op}"
        if status.in_progress_op
        else "in_progress_op: none"
    )
    return f"  {name}: git repository, " + ", ".join(parts)


def _format_status(status) -> str:
    lines = ["<git_status>"]
    lines.append(
        "this describes whatever is checked out in the repository right now; "
        "no ref argument selects it"
    )
    lines.append(
        f"branch: {status.current_branch if status.current_branch else '(detached head)'}"
    )
    lines.append(f"dirty: {'yes' if status.is_dirty else 'no'}")
    lines.append(f"main: {'present' if status.has_main else 'absent'}")
    lines.append(f"dev: {'present' if status.has_dev else 'absent'}")
    if status.has_main and status.has_dev:
        lines.append(f"dev_ahead: {status.dev_ahead}")
        lines.append(f"dev_behind: {status.dev_behind}")
    lines.append(_format_paths("changed_files", status.changed_files))
    lines.append(_format_paths("untracked_files", status.untracked_files))
    lines.append(
        f"in_progress_op: {status.in_progress_op}"
        if status.in_progress_op
        else "in_progress_op: none"
    )
    lines.append("</git_status>")
    return "\n".join(lines)


def _format_diff(report) -> str:
    lines = ["<git_diff>"]
    lines.append(f"compares: base '{report.base}' against target '{report.target}'")
    lines.append(f"base: {report.base}")
    lines.append(f"target: {report.target}")
    lines.append(_format_paths("changed_files", report.files))
    if report.patch is not None:
        patch_lines = report.patch.splitlines()
        lines.append("patch:")
        lines.extend(patch_lines[:MAX_PATCH_LINES])
        if len(patch_lines) > MAX_PATCH_LINES:
            lines.append(
                f"… patch truncated: {len(patch_lines) - MAX_PATCH_LINES} of "
                f"{len(patch_lines)} lines omitted"
            )
    else:
        lines.append("patch: (not requested — pass patch=true for the diff body)")
    lines.append("</git_diff>")
    return "\n".join(lines)


def _format_branches(names: tuple[str, ...], prefix: str | None) -> str:
    lines = ["<git_branches>"]
    lines.append(
        "local branches only; prefix is a name filter, not a ref"
        + (f" matched against '{prefix}'" if prefix else "")
    )
    if names:
        lines.append(_format_paths("branches", names))
    else:
        lines.append(
            "branches: (none) — no local branches match, or the repository has "
            "no commits yet"
        )
    lines.append("</git_branches>")
    return "\n".join(lines)


def _format_preflight(tool: str, report) -> str:
    """Format a merge or rebase prediction."""
    lines = [f"<{tool}>"]
    lines.append(
        "prediction only: this call reads git state and applies nothing — "
        "no merge and no rebase was performed"
    )
    lines.append(
        f"can_apply: {report.can_apply} (recommendation, not a guarantee; "
        "conflicting_files and the note below must also be read)"
    )

    if report.conflicting_files:
        lines.append(_format_paths("conflicting_files", report.conflicting_files))
    elif report.hint is not None:
        lines.append(
            "conflicting_files: not determined — conflicts were not simulated, "
            "so an empty list here is not a clean result"
        )
    else:
        lines.append(
            "conflicting_files: (none predicted from a simulated merge; "
            "nothing was applied)"
        )

    if report.overlapping_files:
        lines.append(_format_paths("overlapping_files", report.overlapping_files))
    if report.hint is not None:
        lines.append(f"note: {report.hint}")

    lines.append(f"</{tool}>")
    return "\n".join(lines)


def _manifest_is_excluded(path: Path) -> bool:
    """Whether ``path`` matches the exclusion set, at any depth.

    Every component is tested, not only the leaf. ``path.name`` is the last
    component alone, so on a relative path ``.git/config`` compares as
    "config": testing only the leaf listed every file beneath an excluded
    directory, and the set printed in the output was then not the set applied.
    The suffix is a property of the file, so it is read off the leaf.
    """
    if any(part in MANIFEST_EXCLUDED_DIRS for part in path.parts):
        return True
    return path.suffix in MANIFEST_EXCLUDED_SUFFIXES


def _walk_manifest(base: Path, scope: Path) -> list[Path]:
    """Every file beneath ``scope`` that survives the fixed exclusion set."""
    found: list[Path] = []
    try:
        for candidate in sorted(scope.rglob("*")):
            rel = candidate.relative_to(base)
            if _manifest_is_excluded(rel):
                continue
            if candidate.is_file():
                found.append(rel)
    except OSError:
        pass
    return found


def show(repo_name: str, path: str) -> dict[str, Any]:
    """Read one file from one project."""
    adapter = _DISK_ADAPTER
    if adapter is None:
        return _failure(_no_adapter_message(), _path_string(path))

    if not isinstance(repo_name, str) or not repo_name.strip():
        return _failure(
            "repo_name is required and must be a non-empty string naming one "
            "of the projects the render named",
            _path_string(path),
        )
    if not isinstance(path, str) or not path.strip():
        return _failure(
            "path is required and must be a non-empty project-relative string",
            _path_string(path),
        )

    refusal = _containment_refusal(path)
    if refusal is not None:
        return _failure(refusal, path)

    try:
        directories = adapter.get_project_directories()
    except Exception as ex:
        return _failure(
            f"the project list could not be read: {type(ex).__name__}: {ex}",
            path,
        )

    if repo_name not in directories:
        known = ", ".join(sorted(directories)) or "(none)"
        return _failure(
            f"repository '{repo_name}' is not a project of this channel; "
            f"known repositories: {known}",
            path,
        )

    try:
        root = Path(adapter.get_project_root(repo_name))
        target = root / path
        if target.is_dir():
            return _failure(
                f"path is a directory, not a file: {repo_name}/{path}", path
            )
        if not target.is_file():
            return _failure(f"not a readable file: {root.name}/{path}", path)
        content = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _failure(f"no such file: {repo_name}/{path}", path)
    except IsADirectoryError:
        return _failure(f"path is a directory, not a file: {repo_name}/{path}", path)
    except UnicodeDecodeError:
        return _failure(
            f"{repo_name}/{path} is not valid UTF-8 text, so it cannot be returned",
            path,
        )
    except OSError as ex:
        return _failure(
            f"{repo_name}/{path} could not be read: {type(ex).__name__}: {ex}",
            path,
        )

    return {"status": "ok", "repo_name": repo_name, "path": path, "content": content}


def _write_context() -> tuple[Any, Any]:
    """The domain and prompt bound to this call, or None where nothing is bound.

    An unbound context is not a failure here — the resolver says so, with the
    same sentence the tag route is given. Reading it is a lookup, not a verdict.
    """
    context = request_context.current()
    if context is None:
        return None, None
    return context.get("domain"), context.get("prompt")


def _path_present(adapter: "DiskPort", tokenized_path: str) -> bool:
    """Presence, as the resolver asks it.

    Any read failure answers absent, which is the same reading the tag route's
    fingerprint takes. Narrowing that is a separate item, and the two routes must
    agree on it before either can be changed.
    """
    try:
        adapter.get_file_contents(tokenized_path)
    except Exception:
        return False
    return True


def _file_write(
    tool_name: str,
    repo_name: str,
    path: str,
    content: str | None = None,
) -> dict[str, Any]:
    """The shared body of ``create``, ``update`` and ``delete``.

    Order is: adapter, then the resolver's guards, then the disk. Nothing touches
    the disk before the last refusal. ``content`` is None for ``delete``, which
    takes no content argument at all.
    """
    adapter = _DISK_ADAPTER
    if adapter is None:
        return _failure(_no_adapter_message(), _path_string(path))

    if content is not None and not isinstance(content, str):
        return _failure(
            "content is required and must be the complete file contents as a "
            "string",
            _path_string(path),
        )

    domain, prompt = _write_context()
    refusal, tokenized = file_resolution.resolve_file_write(
        tool_name,
        repo_name,
        path,
        domain,
        prompt,
        lambda candidate: _path_present(adapter, candidate),
    )
    if refusal is not None:
        return _failure(str(refusal), _path_string(path))

    supplied = _path_string(path).strip()

    try:
        if tool_name == file_resolution.DELETE:
            adapter.delete_file(tokenized)
            message = f"delete '{supplied}': file successfully deleted."
        else:
            adapter.write_file(tokenized, content or "")
            message = (
                f"{tool_name} '{supplied}': file successfully "
                f"{'created' if tool_name == file_resolution.CREATE else 'updated'}."
            )
    except Exception as ex:
        return _failure(
            f"{supplied} could not be written to '{repo_name}': "
            f"{type(ex).__name__}: {ex}",
            supplied,
        )

    return {
        "status": "ok",
        "repo_name": _path_string(repo_name).strip(),
        "path": supplied,
        "message": message,
    }


def create(repo_name: str, path: str, content: str) -> dict[str, Any]:
    """Write a new file. Refuses a path that already exists."""
    return _file_write(file_resolution.CREATE, repo_name, path, content)


def update(repo_name: str, path: str, content: str) -> dict[str, Any]:
    """Replace an existing file in full. Refuses a path that does not exist."""
    return _file_write(file_resolution.UPDATE, repo_name, path, content)


def delete(repo_name: str, path: str) -> dict[str, Any]:
    """Remove one file. Refuses a path that does not exist."""
    return _file_write(file_resolution.DELETE, repo_name, path)


def repo_manifest(repo_name: str, path: str | None = None) -> str:
    """One repository's paths, so a path can be grounded before ``show``."""
    root, failure = _resolve_repo_root(repo_name)
    if failure is not None:
        return failure

    name = repo_name.strip()

    if path is not None and not isinstance(path, str):
        return _refusal("path is optional and must be a string or omitted", name)

    scoped = path.strip() if isinstance(path, str) else ""
    if scoped:
        refusal = _containment_refusal(scoped)
        if refusal is not None:
            return _refusal(refusal, name)

    scope = root / scoped if scoped else None

    if scope is not None:
        if scope.is_file():
            return _refusal(
                f"path is a file, not a directory to list: {scoped}", name
            )
        if not scope.exists():
            return _refusal(f"path does not exist in '{name}': {scoped}", name)

    excluded = ", ".join(
        sorted(MANIFEST_EXCLUDED_DIRS | MANIFEST_EXCLUDED_SUFFIXES)
    )

    lines = ["<repo_manifest>"]
    lines.append(f"repository: {name}")
    lines.append(f"scope: {scoped}" if scoped else "scope: top level")
    lines.append(f"excluded: {excluded}")

    if scope is None:
        try:
            children = sorted(root.iterdir())
        except OSError as ex:
            return _refusal(
                f"the directory of repository '{name}' could not be listed: "
                f"{type(ex).__name__}: {ex}",
                name,
            )

        directories: list[str] = []
        top_files: list[str] = []
        for entry in children:
            if _manifest_is_excluded(entry):
                continue
            if entry.is_dir():
                directories.append(f"  {entry.name} ({len(_walk_manifest(root, entry))} files)")
            elif entry.is_file():
                top_files.append(entry.name)

        lines.append("directories:")
        lines.extend(directories if directories else ["  (none)"])
        if top_files:
            lines.append("files:")
            lines.extend(
                f"  {listed}" for listed in _list_or_none(tuple(top_files))
            )
        else:
            lines.append("files: (none)")
        lines.append(
            "note: the top level names directories with their file counts "
            "rather than files; pass path to list recursively"
        )
    else:
        relative = _walk_manifest(root, scope)
        if relative:
            lines.append("files:")
            lines.extend(
                f"  {listed}"
                for listed in _list_or_none(
                    tuple(str(item) for item in relative)
                )
            )
        else:
            lines.append(
                "files: (none) — nothing beneath this path survives the "
                "exclusion set"
            )

    lines.append(_MANIFEST_SHOW_ASYMMETRY)
    lines.append("</repo_manifest>")
    return "\n".join(lines)


def _read_test_command(root: Path) -> tuple[str, str | None]:
    """The configured test command, or a stated reading saying there is none."""
    try:
        from backend.core import entities as e

        relative = str(e.PudAssets.Configs.configuration_file.value)
        config_path = root / relative
    except Exception as ex:
        return "", f"the configuration path could not be resolved: {type(ex).__name__}: {ex}"

    try:
        raw = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "", (
            f"no configuration file at {relative}, so no test command is "
            "configured for this repository"
        )
    except UnicodeDecodeError:
        return "", f"{relative} is not valid UTF-8 text, so no test command can be read from it"
    except OSError as ex:
        return "", f"{relative} could not be read: {type(ex).__name__}: {ex}"

    try:
        from backend.adapters.yaml_parser import RuamelYamlParserAdapter

        data = RuamelYamlParserAdapter().get_as_dict(raw)
    except Exception as ex:
        return "", f"{relative} exists but could not be parsed: {ex}"

    section = data.get("system")
    if not isinstance(section, dict):
        return "", f"{relative} declares no 'system' section, so no test command is configured"

    command = section.get("test_command")
    if not isinstance(command, str) or not command.strip():
        return "", f"{relative} configures no 'system.test_command'"

    return command.strip(), None


def run_tests(repo_name: str) -> str:
    """Run the repository's configured test command and report the output."""
    root, failure = _resolve_repo_root(repo_name)
    if failure is not None:
        return failure

    name = repo_name.strip()
    command, reading = _read_test_command(root)
    if reading is not None:
        return "\n".join(
            [
                "<run_tests>",
                f"repository: {name}",
                f"not run: {reading}",
                "</run_tests>",
            ]
        )

    try:
        process = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            cwd=str(root),
            timeout=TEST_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return "\n".join(
            [
                "<run_tests>",
                f"repository: {name}",
                f"command: {command}",
                f"the test command timed out after {TEST_TIMEOUT_SECONDS} seconds",
                "</run_tests>",
            ]
        )
    except Exception as ex:
        return _refusal(
            f"the test command could not be run: {type(ex).__name__}: {ex}", name
        )

    output = process.stdout or ""
    if process.stderr:
        output += ("\n" if output else "") + process.stderr

    lines = ["<run_tests>"]
    lines.append(f"repository: {name}")
    lines.append(f"command: {command}")
    lines.append(f"exit_code: {process.returncode}")
    if output.strip():
        body = output.splitlines()
        lines.append("output:")
        lines.extend(body[:MAX_PATCH_LINES])
        if len(body) > MAX_PATCH_LINES:
            lines.append(
                f"… output truncated: {len(body) - MAX_PATCH_LINES} of "
                f"{len(body)} lines omitted"
            )
    else:
        lines.append("output: (the command produced nothing on stdout or stderr)")
    lines.append("</run_tests>")
    return "\n".join(lines)


def section_edit(doc_name: str, section_header: str, content: str) -> dict[str, Any]:
    """Replace the body of one section of one rendered document."""
    adapter = _DISK_ADAPTER
    if adapter is None:
        return _failure(_no_adapter_message())

    context = request_context.current()
    if context is None:
        return _failure(_NO_CONTEXT)
    domain = context.get("domain")
    prompt = context.get("prompt")
    if domain is None or prompt is None:
        return _failure(_NO_CONTEXT)

    if not isinstance(doc_name, str) or not doc_name.strip():
        return _failure(
            "doc_name is required and must be a non-empty string naming one "
            "of the documents the render declared"
        )
    if not isinstance(section_header, str) or not section_header.strip():
        return _failure(
            "section_header is required and must be a non-empty string naming "
            "one of the sections that document declares"
        )
    if not isinstance(content, str):
        return _failure(
            "content is required and must be the replacement body as a string"
        )

    doc_name = doc_name.strip()
    section_header = section_header.strip()

    error, file_obj = document_resolution.resolve_document_edit(
        SECTION_EDIT, doc_name, section_header, domain, prompt
    )
    if error is not None:
        return _failure(error)

    path = file_obj.path
    try:
        raw = adapter.get_file_contents(path)
    except Exception as ex:
        return _failure(
            f"cannot read {path}: {type(ex).__name__}: {ex}", path
        )

    spec = file_obj.truncation_spec
    if spec is None:
        region: tuple[int, int] = (0, len(raw))
    else:
        computed = document_resolution.region_offsets(raw, spec)
        if isinstance(computed, str):
            return _failure(computed, path)
        region = computed

    new_raw = document_resolution.splice(raw, region[0], region[1], content)
    try:
        adapter.write_file(path, new_raw)
    except Exception as ex:
        return _failure(
            f"{path} could not be written: {type(ex).__name__}: {ex}", path
        )

    return {
        "status": "ok",
        "doc_name": doc_name,
        "section_header": section_header,
        "path": path,
        "message": (
            f"section_edit '{doc_name}' (section '{section_header}'): "
            "section successfully edited."
        ),
    }


def doc_edit(doc_name: str, content: str) -> dict[str, Any]:
    """Replace one rendered document in full.

    ``content`` is the whole new document, section markers included. Nothing is
    merged and nothing is preserved: the previous document is discarded, so a
    caller sending a body rather than a document silently destroys the rest of
    the file. That is why the declaration says the whole document is replaced,
    and why ``section_edit`` — not this — is the tool for a partial change.

    There is no region computation and no truncation spec consulted. The
    executor's ``spec is None -> (0, len(raw))`` branch exists for a file
    declaring no sections; here the spec is irrelevant, which is the difference
    from ``section_edit`` rather than a subset of it. The document is read only
    to be replaced, so nothing is read at all.

    Order is: adapter, then the context, then the arguments, then resolve, then
    write. Nothing touches the disk before the last refusal.

    Two ``doc_edit`` calls on one document in one round are both applied, and
    both return ``status: ok``. Each call rewrites the whole file, so the second
    wins and the first is gone without either caller being told. That is the
    settled behaviour of this route and not a defect to fix here; the tag route
    refuses intersecting regions instead, so the two disagree by design.
    """
    adapter = _DISK_ADAPTER
    if adapter is None:
        return _failure(_no_adapter_message())

    context = request_context.current()
    if context is None:
        return _failure(_NO_CONTEXT)
    domain = context.get("domain")
    prompt = context.get("prompt")
    if domain is None or prompt is None:
        return _failure(_NO_CONTEXT)

    if not isinstance(doc_name, str) or not doc_name.strip():
        return _failure(
            "doc_name is required and must be a non-empty string naming one "
            "of the documents the render declared"
        )
    if not isinstance(content, str):
        return _failure(
            "content is required and must be the complete replacement "
            "document as a string"
        )

    doc_name = doc_name.strip()

    error, file_obj = document_resolution.resolve_document_edit(
        DOC_EDIT, doc_name, None, domain, prompt
    )
    if error is not None:
        return _failure(error)

    path = file_obj.path
    try:
        adapter.write_file(path, content)
    except Exception as ex:
        return _failure(
            f"{path} could not be written: {type(ex).__name__}: {ex}", path
        )

    return {
        "status": "ok",
        "doc_name": doc_name,
        "path": path,
        "message": (
            f"doc_edit '{doc_name}': whole document successfully replaced."
        ),
    }


def get_repos() -> str:
    """Every project the render names, with its git identity where readable."""
    adapter = _DISK_ADAPTER
    if adapter is None:
        return _refusal(_no_adapter_message(), "")

    try:
        directories = adapter.get_project_directories()
    except Exception as ex:
        return _refusal(
            f"the project list could not be read: {type(ex).__name__}: {ex}", ""
        )

    entries: list[str] = []
    for name in sorted(directories):
        try:
            root = Path(adapter.get_project_root(name))
        except Exception as ex:
            entries.append(
                f"  {name}: could not be resolved ({type(ex).__name__}: {ex})"
            )
            continue

        try:
            status = _reader(root).status()
        except GitOpsError as ex:
            hint = f" — {ex.hint}" if getattr(ex, "hint", None) else ""
            entries.append(f"  {name}: no git reading: {ex.message}{hint}")
            continue
        except Exception as ex:
            entries.append(
                f"  {name}: no git reading: {type(ex).__name__}: {ex}"
            )
            continue

        entries.append(_format_repo_entry(name, status))

    return _format_repos(entries)


def git_status(repo_name: str) -> str:
    """One repository's working state."""
    root, failure = _resolve_repo_root(repo_name)
    if failure is not None:
        return failure

    try:
        status = _reader(root).status()
    except GitOpsError as ex:
        return _git_failure(ex, repo_name)
    except Exception as ex:
        return _refusal(
            f"git_status could not be read: {type(ex).__name__}: {ex}", repo_name
        )

    return _format_status(status)


def git_diff(repo_name: str, base: str, target: str, patch: bool = False) -> str:
    """The paths differing between two refs, and optionally the diff body."""
    root, failure = _resolve_repo_root(repo_name)
    if failure is not None:
        return failure

    for name, value in (("base", base), ("target", target)):
        refusal = _require_ref(name, value, repo_name)
        if refusal is not None:
            return refusal

    if patch is not None and not isinstance(patch, bool):
        return _refusal(
            "patch is optional and must be a boolean or omitted", repo_name
        )

    try:
        report = _reader(root).diff(
            base.strip(), target.strip(), include_patch=bool(patch)
        )
    except GitOpsError as ex:
        return _git_failure(ex, repo_name)
    except Exception as ex:
        return _refusal(
            f"git_diff could not be read: {type(ex).__name__}: {ex}", repo_name
        )

    return _format_diff(report)


def git_branches(repo_name: str, prefix: str | None = None) -> str:
    """The local branches of one repository."""
    root, failure = _resolve_repo_root(repo_name)
    if failure is not None:
        return failure

    if prefix is not None and not isinstance(prefix, str):
        return _refusal(
            "prefix is optional and must be a string or omitted", repo_name
        )

    prefix = prefix.strip() if isinstance(prefix, str) else None

    try:
        names = _reader(root).list_branches(prefix)
    except GitOpsError as ex:
        return _git_failure(ex, repo_name)
    except Exception as ex:
        return _refusal(
            f"git_branches could not be read: {type(ex).__name__}: {ex}", repo_name
        )

    return _format_branches(names, prefix)


def git_can_merge(repo_name: str, child: str, parent: str) -> str:
    """Predict whether ``child`` would merge into ``parent``. Applies nothing."""
    root, failure = _resolve_repo_root(repo_name)
    if failure is not None:
        return failure

    for name, value in (("child", child), ("parent", parent)):
        refusal = _require_ref(name, value, repo_name)
        if refusal is not None:
            return refusal

    try:
        report = _reader(root).can_merge(child.strip(), parent.strip())
    except GitOpsError as ex:
        return _git_failure(ex, repo_name)
    except Exception as ex:
        return _refusal(
            f"git_can_merge could not be read: {type(ex).__name__}: {ex}", repo_name
        )

    return _format_preflight(GIT_CAN_MERGE, report)


def git_can_rebase(repo_name: str, child: str, parent: str) -> str:
    """Predict whether ``child`` would rebase onto ``parent``. Applies nothing."""
    root, failure = _resolve_repo_root(repo_name)
    if failure is not None:
        return failure

    for name, value in (("child", child), ("parent", parent)):
        refusal = _require_ref(name, value, repo_name)
        if refusal is not None:
            return refusal

    try:
        report = _reader(root).can_rebase(child.strip(), parent.strip())
    except GitOpsError as ex:
        return _git_failure(ex, repo_name)
    except Exception as ex:
        return _refusal(
            f"git_can_rebase could not be read: {type(ex).__name__}: {ex}", repo_name
        )

    return _format_preflight(GIT_CAN_REBASE, report)


TOOLS: list[tuple[str, Callable[..., Any]]] = [
    (SHOW, show),
    (SECTION_EDIT, section_edit),
    (DOC_EDIT, doc_edit),
    (CREATE, create),
    (UPDATE, update),
    (DELETE, delete),
    (REPO_LIST, get_repos),
    (REPO_MANIFEST, repo_manifest),
    (RUN_TESTS, run_tests),
    (GIT_STATUS, git_status),
    (GIT_DIFF, git_diff),
    (GIT_BRANCHES, git_branches),
    (GIT_CAN_MERGE, git_can_merge),
    (GIT_CAN_REBASE, git_can_rebase),
]


def _adapter_dependent_names() -> frozenset[str]:
    """The declared tools that need somewhere to read from.

    Derived from ``TOOLS``, so by construction it is every declared tool and the
    no-adapter branch of ``active_tools`` returns an empty list. The derivation
    carries no per-tool marker today; the carry-over about that is open under I.
    """
    return frozenset(name for name, _fn in TOOLS)


def active_tools() -> list[tuple[str, Callable[..., Any]]]:
    """The tools this process can serve right now."""
    if _DISK_ADAPTER is None:
        unavailable = _adapter_dependent_names()
        return [entry for entry in TOOLS if entry[0] not in unavailable]
    return list(TOOLS)


def build_dispatch(disk_adapter: "DiskPort | None" = None) -> dict[str, Callable[..., Any]]:
    """The call table the in-process channel dispatches through."""
    if disk_adapter is not None:
        bind_disk_adapter(disk_adapter)
    return {name: fn for name, fn in active_tools()}


def python_mcp_available() -> bool:
    """Whether the server library is importable."""
    try:
        import mcp.server.mcpserver  # noqa: F401
    except ImportError:
        return False
    return True


def build_server(disk_adapter: "DiskPort | None" = None):
    """The MCP server, registered but not started."""
    if disk_adapter is not None:
        bind_disk_adapter(disk_adapter)

    from mcp.server.mcpserver import MCPServer

    server = MCPServer(SERVER_NAME)
    for _name, fn in active_tools():
        server.tool()(fn)
    return server


class ServerHandle:
    """A tool channel, optionally a running streamable-http server."""

    def __init__(
        self,
        server,
        uvicorn_server,
        thread,
        url: str | None = NO_ENDPOINT,
        channel=None,
    ):
        self.server = server
        self.uvicorn_server = uvicorn_server
        self.thread = thread
        self.url = url
        self._channel = channel if channel is not None else InProcessChannel()

    @classmethod
    def channel_only(cls) -> "ServerHandle":
        """A handle with a channel and no server, no transport, no thread."""
        return cls(server=None, uvicorn_server=None, thread=None)

    @property
    def channel(self):
        """The in-process dispatch surface the proxy executes through."""
        return self._channel

    @property
    def has_endpoint(self) -> bool:
        """Whether this handle exposes an MCP endpoint."""
        return self.url is not None

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def stop(self) -> None:
        """Ask the server to exit and wait for the thread, best effort."""
        if self.uvicorn_server is not None:
            self.uvicorn_server.should_exit = True
        if self.thread is not None:
            self.thread.join(timeout=_STOP_GRACE_SECONDS)


def build_channel_handle(disk_adapter: "DiskPort | None" = None) -> ServerHandle:
    """The channel-only route to ``InProcessChannel``."""
    if disk_adapter is not None:
        bind_disk_adapter(disk_adapter)
    return ServerHandle.channel_only()


def start_streamable_http(
    server,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    path: str = DEFAULT_HTTP_PATH,
) -> ServerHandle:
    """Serve ``server`` over streamable-http on a daemon thread."""
    import uvicorn

    app = server.streamable_http_app()
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        lifespan="on",
    )
    uvicorn_server = uvicorn.Server(config)
    thread = threading.Thread(
        target=uvicorn_server.run,
        name="clanker-mcp-http",
        daemon=True,
    )
    thread.start()

    deadline = time.monotonic() + _STARTUP_GRACE_SECONDS
    while not uvicorn_server.started and thread.is_alive():
        if time.monotonic() > deadline:
            break
        time.sleep(0.05)

    return ServerHandle(
        server=server,
        uvicorn_server=uvicorn_server,
        thread=thread,
        url=f"http://{host}:{port}{path}",
    )


class InProcessChannel:
    """Dispatches a tool call inside this process."""

    def __init__(self, dispatch: dict[str, Callable[..., Any]] | None = None):
        self._dispatch = dispatch if dispatch is not None else build_dispatch()

    def call_tool(self, name: str, arguments: dict | None = None) -> Any:
        fn = self._dispatch.get(name)
        if fn is None:
            raise KeyError(f"no implementation registered for '{name}'")
        return fn() if not arguments else fn(**arguments)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="clanker MCP server")
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve streamable-http instead of the stdio default",
    )
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=DEFAULT_PORT)
    args = parser.parse_args(argv)

    server = build_server()

    if args.http:
        handle = start_streamable_http(server, host=args.host, port=args.port)
        print(f"MCP server listening on {handle.url}. Ctrl-C to stop.")
        try:
            while handle.running:
                time.sleep(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            handle.stop()
        return 0

    print(
        f"{SERVER_NAME}: serving over stdio with no disk adapter bound, so no "
        "tool is served. Ctrl-D to exit."
    )
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())