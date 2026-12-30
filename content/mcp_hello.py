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

if TYPE_CHECKING:
    from backend.core import entities as e
    from backend.core.engine_deps import DiskPort

SERVER_NAME = "clanker-hello"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8788
DEFAULT_HTTP_PATH = "/mcp"
_STARTUP_GRACE_SECONDS = 5.0
_STOP_GRACE_SECONDS = 5.0

MAX_LISTED_FILES = 60
MAX_LISTED_DIRECTORIES = 60
MAX_PATCH_LINES = 400

TEST_TIMEOUT_SECONDS = 10

NO_ENDPOINT = None

_NO_CONTEXT = (
    "no render context is bound to this call, so doc_name cannot be "
    "resolved to a document"
)

_NO_AGENT = (
    "no agent is bound to this call, so there is no fileset to measure the "
    "target against and it cannot be grounded"
)


def bind_disk_adapter(adapter: "DiskPort | None") -> None:
    global _DISK_ADAPTER
    _DISK_ADAPTER = adapter


def get_disk_adapter() -> "DiskPort | None":
    return _DISK_ADAPTER


def _declared(holder: Any, key: str) -> Any:
    if holder is None:
        return None
    if isinstance(holder, dict):
        return holder.get(key)
    return getattr(holder, key, None)


def _format_declared(value: Any) -> str:
    if value is None:
        return "(none)"
    if isinstance(value, str):
        return value if value.strip() else "(none)"
    try:
        items = list(value)
    except TypeError:
        return str(value)
    rendered: list[str] = []
    for item in items:
        if isinstance(item, str):
            entry: Any = item
        elif isinstance(item, dict):
            entry = item.get("value")
        else:
            entry = getattr(item, "value", None)
        if entry is None:
            continue
        entry = str(entry)
        if entry.strip():
            rendered.append(entry)
    return ", ".join(rendered) if rendered else "(none)"


def _log_agent(tool_name: str) -> None:
    context = request_context.current()
    agent = context.get("agent") if context is not None else None
    fileset = _declared(agent, "fileset")
    print(
        f"[{SERVER_NAME}] {tool_name}: "
        f"agent {_format_declared(_declared(agent, 'name'))} "
        f"home {_format_declared(_declared(agent, 'home'))} "
        f"branches {_format_declared(_declared(fileset, 'branches'))} "
        f"includes {_format_declared(_declared(fileset, 'includes'))} "
        f"excludes {_format_declared(_declared(fileset, 'excludes'))}"
    )


def _failure(
    message: str,
    path: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"status": "error", "error": message}
    if path is not None:
        payload["path"] = path
    return payload


def _path_string(path: Any) -> str:
    return path if isinstance(path, str) else ""


def _no_adapter_message() -> str:
    return (
        "no disk adapter is bound to the tool channel, so there is no "
        "tree to read from"
    )


def _refusal(message: str, repo_name: Any) -> str:
    return (
        f"{message} (repo_name: {_path_string(repo_name) or '(missing)'})"
    )


def _git_failure(ex: GitOpsError, repo_name: Any) -> str:
    hint = getattr(ex, "hint", None)
    return _refusal(
        f"{ex.message}" + (f" — note: {hint}" if hint else ""), repo_name
    )


def _resolve_repo_root(repo_name: Any) -> tuple[Path | None, str | None]:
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
    return GitCliReader(root)


def _require_ref(name: str, value: Any, repo_name: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return _refusal(
            f"{name} is required and must be a non-empty ref naming a commit in "
            f"'{_path_string(repo_name)}'",
            repo_name,
        )
    return None


def _list_or_none(items: tuple[str, ...] | list[str], cap: int = MAX_LISTED_FILES) -> list[str]:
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
    lines = [f"<{tool}>"]
    lines.append(
        "prediction only: this call reads git state and applies nothing — "
        "no merge and no rebase was performed"
    )
    lines.append(
        f"can_apply: {report.can_apply} (recommendation, not a guarantee; "
        f"conflicting_files and the note below must also be read)"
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


def _walk_manifest(base: Path, scope: Path) -> list[Path]:
    found: list[Path] = []
    try:
        for candidate in sorted(scope.rglob("*")):
            if candidate.is_file():
                found.append(candidate.relative_to(base))
    except OSError:
        pass
    return found


def _format_manifest_children(
    root: Path, name: str, scoped: str, scope: Path
) -> str:
    try:
        children = sorted(scope.iterdir())
    except OSError as ex:
        return _refusal(
            f"the directory '{scoped}' of repository '{name}' could not be "
            f"listed: {type(ex).__name__}: {ex}",
            name,
        )

    directories: list[str] = []
    files: list[str] = []
    for entry in children:
        try:
            if entry.is_dir():
                directories.append(
                    f"  {entry.name} ({len(_walk_manifest(root, entry))} files)"
                )
            elif entry.is_file():
                files.append(f"  {entry.name}")
        except OSError:
            continue

    lines = ["<repo_manifest>"]
    lines.append(f"repository: {name}")
    lines.append(f"scope: {scoped}" if scoped else "scope: repository root")
    lines.append(
        "directories: one level only, each with the number of files it holds "
        "recursively; pass path to read a level deeper"
    )
    lines.append("directories:")
    lines.extend(
        _list_or_none(directories, MAX_LISTED_DIRECTORIES)
        if directories
        else ["  (none)"]
    )
    lines.append("files:")
    lines.extend(_list_or_none(files) if files else ["  (none)"])
    lines.append("</repo_manifest>")
    return "\n".join(lines)


def show(repo_name: str, path: str) -> dict[str, Any]:
    _log_agent(SHOW)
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


def _path_present(adapter: "DiskPort", tokenized_path: str) -> bool:
    try:
        adapter.get_file_contents(tokenized_path)
    except Exception:
        return False
    return True


def _bound_agent() -> Any:
    """The agent this call is serving, or None when nothing is bound.

    Not the same lookup as ``_log_agent``'s: that one tolerates no context and
    logs what it has, while a write needs an agent to exist at all, because the
    fileset is the only thing a write target can be measured against.
    """
    context = request_context.current()
    if context is None:
        return None
    return context.get("agent")


def _file_write(
    tool_name: str,
    repo_name: str,
    path: str,
    content: str | None = None,
) -> dict[str, Any]:
    """Ground one write on the agent fileset rather than on the render.

    The scope gate in ``MCPClient.call`` has already measured this path against
    the agent's fileset, so what is left here is the grounding that gate does
    not carry: that an agent is bound at all, that the arguments are usable,
    and that the target is present or absent as this tool requires.

    The refusal wording of the render catalogue is not reproduced. A write
    refused for scope says so from the gate, upstream of this function, and
    repeating it here would state the same refusal twice.
    """
    adapter = _DISK_ADAPTER
    if adapter is None:
        return _failure(_no_adapter_message(), _path_string(path))

    if _bound_agent() is None:
        return _failure(_NO_AGENT, _path_string(path))

    if content is not None and not isinstance(content, str):
        return _failure(
            "content is required and must be the complete file contents as a "
            "string",
            _path_string(path),
        )

    if not isinstance(repo_name, str) or not repo_name.strip():
        return _failure(
            "repo_name is required and must be a non-empty string naming one "
            "of the projects the render named",
            _path_string(path),
        )

    repo = repo_name.strip()

    if not isinstance(path, str) or not path.strip():
        return _failure(
            "path is required and must be a non-empty project-relative string",
            _path_string(path),
        )

    supplied = path.strip()

    refusal = _containment_refusal(supplied)
    if refusal is not None:
        return _failure(f"{tool_name} '{supplied}': {refusal}", supplied)

    tokenized = file_resolution.tokenize_path(repo, supplied)
    present = _path_present(adapter, tokenized)

    if tool_name == file_resolution.CREATE:
        if present:
            return _failure(
                f"{tool_name} '{supplied}': the file already exists; "
                "use update to replace it",
                supplied,
            )
    elif not present:
        return _failure(
            f"{tool_name} '{supplied}': no such file exists, so there "
            "is nothing to act on; use create to make it",
            supplied,
        )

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
        "repo_name": repo,
        "path": supplied,
        "message": message,
    }


def create(repo_name: str, path: str, content: str) -> dict[str, Any]:
    _log_agent(CREATE)
    return _file_write(file_resolution.CREATE, repo_name, path, content)


def update(repo_name: str, path: str, content: str) -> dict[str, Any]:
    _log_agent(UPDATE)
    return _file_write(file_resolution.UPDATE, repo_name, path, content)


def delete(repo_name: str, path: str) -> dict[str, Any]:
    _log_agent(DELETE)
    return _file_write(file_resolution.DELETE, repo_name, path)


def repo_manifest(repo_name: str, path: str | None = None) -> str:
    _log_agent(REPO_MANIFEST)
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

    scope = root / scoped if scoped else root

    if scope.is_file():
        try:
            size = scope.stat().st_size
        except OSError as ex:
            return _refusal(
                f"the size of '{scoped}' in repository '{name}' could not be "
                f"read: {type(ex).__name__}: {ex}",
                name,
            )
        return "\n".join(
            [
                "<repo_manifest>",
                f"repository: {name}",
                f"path: {scoped}",
                "exists: yes",
                f"size_bytes: {size}",
                "note: this names a file, not a directory, so there is "
                "nothing to list beneath it",
                "</repo_manifest>",
            ]
        )

    if not scope.is_dir():
        return _refusal(f"path does not exist in '{name}': {scoped}", name)

    return _format_manifest_children(root, name, scoped, scope)


def _read_test_command(root: Path) -> tuple[str, str | None]:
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
    _log_agent(RUN_TESTS)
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
    _log_agent(SECTION_EDIT)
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
        return _failure(f"cannot read {path}: {type(ex).__name__}: {ex}", path)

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
    _log_agent(DOC_EDIT)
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
    _log_agent(REPO_LIST)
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
            entries.append(f"  {name}: could not be resolved ({type(ex).__name__}: {ex})")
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
    _log_agent(GIT_STATUS)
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
    _log_agent(GIT_DIFF)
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
    _log_agent(GIT_BRANCHES)
    root, failure = _resolve_repo_root(repo_name)
    if failure is not None:
        return failure

    if prefix is not None and not isinstance(prefix, str):
        return _refusal("prefix is optional and must be a string or omitted", repo_name)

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
    _log_agent(GIT_CAN_MERGE)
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
    _log_agent(GIT_CAN_REBASE)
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
    return frozenset(name for name, _fn in TOOLS)


def active_tools() -> list[tuple[str, Callable[..., Any]]]:
    if _DISK_ADAPTER is None:
        unavailable = _adapter_dependent_names()
        return [entry for entry in TOOLS if entry[0] not in unavailable]
    return list(TOOLS)


def build_dispatch(disk_adapter: "DiskPort | None" = None) -> dict[str, Callable[..., Any]]:
    if disk_adapter is not None:
        bind_disk_adapter(disk_adapter)
    return {name: fn for name, fn in active_tools()}


def python_mcp_available() -> bool:
    try:
        import mcp.server.mcpserver
    except ImportError:
        return False
    return True


def build_server(disk_adapter: "DiskPort | None" = None):
    if disk_adapter is not None:
        bind_disk_adapter(disk_adapter)

    from mcp.server.mcpserver import MCPServer

    server = MCPServer(SERVER_NAME)
    for _name, fn in active_tools():
        server.tool()(fn)
    return server


class ServerHandle:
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
        return cls(server=None, uvicorn_server=None, thread=None)

    @property
    def channel(self):
        return self._channel

    @property
    def has_endpoint(self) -> bool:
        return self.url is not None

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def stop(self) -> None:
        if self.uvicorn_server is not None:
            self.uvicorn_server.should_exit = True
        if self.thread is not None:
            self.thread.join(timeout=_STOP_GRACE_SECONDS)


def build_channel_handle(disk_adapter: "DiskPort | None" = None) -> ServerHandle:
    if disk_adapter is not None:
        bind_disk_adapter(disk_adapter)
    return ServerHandle.channel_only()


def start_streamable_http(
    server,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    path: str = DEFAULT_HTTP_PATH,
) -> ServerHandle:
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
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)

    server = build_server()

    if args.http:
        handle = start_streamable_http(server, host=args.host, port=args.port)
        print(f"MCP server listening on {handle.url}. Ctrl-C to exit.")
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