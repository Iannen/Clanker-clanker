from __future__ import annotations

from collections.abc import Callable
from pathlib import PurePosixPath
import re

from backend.core import entities as e

CREATE = "create"
UPDATE = "update"
DELETE = "delete"

NO_CONTEXT = "no_context"
BAD_REPO = "bad_repo"
BAD_PATH = "bad_path"
NOT_IN_CATALOGUE = "not_in_catalogue"
WRONG_TOOL = "wrong_tool"

CODES = (
    NO_CONTEXT,
    BAD_REPO,
    BAD_PATH,
    NOT_IN_CATALOGUE,
    WRONG_TOOL,
)

_CREATING = frozenset({CREATE})
_CHECKS_CATALOGUE = frozenset({UPDATE, DELETE})


class FileWriteRefusal:
    """A write refusal: a stable code plus the sentence both routes say.

    The code is what a caller maps onto an exception type; the sentence is what
    the model is told, and ``str`` of this object is always that sentence, so a
    refusal can be compared across the tag route and the channel route without
    either side knowing how the other represents it.
    """

    def __init__(
        self,
        code: str,
        message: str,
        tool_name: str,
        path: str = "",
    ):
        self.code = code
        self.message = message
        self.tool_name = tool_name
        self.path = path

    def __str__(self) -> str:
        return self.message

    def __repr__(self) -> str:
        return f"FileWriteRefusal(code={self.code!r}, message={self.message!r})"


def containment_refusal(path: str) -> str | None:
    """Why ``path`` may not be resolved, or None if it may be attempted."""
    if path.startswith("/"):
        return "path must be project-relative; an absolute path was refused"
    if ".." in PurePosixPath(path.replace("\\", "/")).parts:
        return (
            "path must stay inside the repository; a '..' component was "
            "refused rather than resolved"
        )
    return None


def clean_content(text: str) -> str:
    """Trim outer blank lines and remove matching enveloping fences.

    The body the tag parser used to hold on itself. It lives here so the tag
    route and any other producer of persisted file content reach one
    implementation.

    A fence pair is removed only when the final line is the fence character
    repeated at the opener's run length. An unterminated trailing fence is
    content, not decoration, so text ending in a partial fence is persisted
    whole. Interior lines are never consulted.
    """
    lines = text.splitlines()

    def _strip_blank_lines(seq: list[str]) -> list[str]:
        start = 0
        end = len(seq)
        while start < len(seq) and seq[start].strip() == "":
            start += 1
        while end > start and seq[end - 1].strip() == "":
            end -= 1
        return seq[start:end]

    lines = _strip_blank_lines(lines)
    if len(lines) >= 2:
        open_match = re.match(r"^[ \t]*(`{3,}|'{3,})[^\n]*$", lines[0])
        close_line = lines[-1].strip()
        if open_match:
            fence_run = open_match.group(1)
            fence_char = fence_run[0]
            if close_line == fence_char * len(fence_run):
                lines = lines[1:-1]

    return "\n".join(lines)


def tokenize_path(repo_name: str, path: str) -> str:
    """The one prefix site for the three writes."""
    return f"{e.PathTokens.PROJECTS}/{repo_name}/{path}"


def _collect_sources(
    domain: e.Domain | None, prompt: e.Prompt | None
) -> list[list[e.Resolver]]:
    """The resolver lists to walk, in the order the render declares them.

    Deliberately not the same shape as ``document_resolution._collect_sources``,
    and the difference is worth reading before changing either. Two deviations:
    the domain is walked when ``prompt is None``, where ``document_resolution``
    requires a prompt; and the ``inherit_domain`` gate is applied inside the
    prompt branch rather than unconditionally.

    The consequence is a second catalogue that disagrees with the first in
    exactly the prompt-less case. ``ExecutorServiceImpl._meta_catalogue`` returns
    an empty set when ``prompt is None`` and hands that to the ``Show`` branch,
    while a write consults the set built here, which is non-empty in that same
    case. One round with no prompt can therefore have ``show`` refusing a path
    and ``update`` accepting it. ``ExecutorServiceImpl._meta_catalogue`` records
    the same divergence from its own side.

    Reconciling them is an open item and is not done here. Either resolution is a
    behaviour change rather than a refactor: aligning the gate makes the
    prompt-less case a real refusal on both routes and breaks the tests the
    fallback exists for, and folding the two collectors into one forces the same
    choice. Neither route has a test saying what a write does when ``prompt is
    None``, which is why the divergence survived review.
    """
    sources: list[list[e.Resolver]] = []
    if prompt is not None:
        if prompt.render.inherit_domain and domain is not None:
            sources.append(domain.resolvers)
        sources.append(prompt.render.resolvers)
    elif domain is not None:
        sources.append(domain.resolvers)
    return sources


def _catalogue(domain: e.Domain | None, prompt: e.Prompt | None) -> set[str]:
    found: set[str] = set()
    for resolvers in _collect_sources(domain, prompt):
        for resolver in resolvers:
            if isinstance(resolver, e.RepoContentResolver):
                found.update(resolver.meta_files)
    return found


def resolve_file_write(
    tool_name: str,
    repo_name: str,
    path: str,
    domain: e.Domain | None,
    prompt: e.Prompt | None,
    exists: Callable[[str], bool],
) -> tuple[FileWriteRefusal | None, str | None]:
    """The tokenized path a write targets, or the refusal.

    ``(None, path)`` on success, ``(refusal, None)`` on every refusal, error
    first. ``exists`` is handed the tokenized path and answers presence; it is
    a parameter because presence is a disk fact and this module holds no
    adapter. Every refusal carries a code for the caller to map and a sentence
    that ``str`` returns, so both routes can say the same thing.

    ``repo_name`` is checked to be a non-empty string and nothing more. Whether
    it names a project is a fact about the tree, and this module holds no
    adapter to ask; the caller that does hold one is responsible for grounding it
    before it reaches here, or of not grounding it at all and saying so.
    """
    supplied_path = path if isinstance(path, str) else ""

    if domain is None and prompt is None:
        return (
            FileWriteRefusal(
                NO_CONTEXT,
                (
                    f"{tool_name}: no render context is bound, so the "
                    "repository catalogue cannot be resolved"
                ),
                tool_name,
                supplied_path,
            ),
            None,
        )

    if not isinstance(repo_name, str) or not repo_name.strip():
        return (
            FileWriteRefusal(
                BAD_REPO,
                (
                    f"{tool_name}: repo_name is required and must be a "
                    "non-empty string naming one of the projects the render "
                    "named"
                ),
                tool_name,
                supplied_path,
            ),
            None,
        )

    repo = repo_name.strip()

    if not isinstance(path, str) or not path.strip():
        return (
            FileWriteRefusal(
                BAD_PATH,
                (
                    f"{tool_name}: path is required and must be a non-empty "
                    "project-relative string"
                ),
                tool_name,
            ),
            None,
        )

    raw_path = path.strip()

    refusal = containment_refusal(raw_path)
    if refusal is not None:
        return (
            FileWriteRefusal(
                BAD_PATH, f"{tool_name} '{raw_path}': {refusal}", tool_name, raw_path
            ),
            None,
        )

    if tool_name in _CHECKS_CATALOGUE and raw_path not in _catalogue(domain, prompt):
        return (
            FileWriteRefusal(
                NOT_IN_CATALOGUE,
                (
                    f"{tool_name} '{raw_path}': path is not one of the meta "
                    "files the render declared, so there is nothing to write "
                    "against"
                ),
                tool_name,
                raw_path,
            ),
            None,
        )

    tokenized = tokenize_path(repo, raw_path)
    present = bool(exists(tokenized))

    if tool_name in _CREATING:
        if present:
            return (
                FileWriteRefusal(
                    WRONG_TOOL,
                    (
                        f"{tool_name} '{raw_path}': the file already exists; "
                        "use update to replace it"
                    ),
                    tool_name,
                    raw_path,
                ),
                None,
            )
    elif not present:
        return (
            FileWriteRefusal(
                WRONG_TOOL,
                (
                    f"{tool_name} '{raw_path}': no such file exists, so there "
                    "is nothing to act on; use create to make it"
                ),
                tool_name,
                raw_path,
            ),
            None,
        )

    return None, tokenized


__all__ = [
    "CREATE",
    "UPDATE",
    "DELETE",
    "NO_CONTEXT",
    "BAD_REPO",
    "BAD_PATH",
    "NOT_IN_CATALOGUE",
    "WRONG_TOOL",
    "CODES",
    "FileWriteRefusal",
    "containment_refusal",
    "clean_content",
    "tokenize_path",
    "resolve_file_write",
]