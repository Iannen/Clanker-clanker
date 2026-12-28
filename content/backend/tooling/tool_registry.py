from __future__ import annotations

from collections.abc import Iterable
from typing import Any

SHOW = "show"
SECTION_EDIT = "section_edit"
DOC_EDIT = "doc_edit"

# The write side of the file tools. These three are the MCP face of the create,
# update and delete tag shapes: same guards, same refusal text, reached from
# ``file_resolution`` on both routes.
CREATE = "create"
UPDATE = "update"
DELETE = "delete"

# Repository discovery and read-side git. None of these declares
# ``requires_context``: the repository is a model-supplied argument, and the two
# discovery tools read the tree rather than render config. A context-bound tool
# refuses over streamable-http, and discovery being unusable there would be the
# worse outcome.
REPO_LIST = "get_repos"
REPO_MANIFEST = "repo_manifest"
RUN_TESTS = "run_tests"
GIT_STATUS = "git_status"
GIT_DIFF = "git_diff"
GIT_BRANCHES = "git_branches"
GIT_CAN_MERGE = "git_can_merge"
GIT_CAN_REBASE = "git_can_rebase"

# name -> declaration. `parameters` is a JSON Schema object; every tool refuses
# unknown keys.
#
# A declaration may carry ``requires_context: True``. That marks a tool whose
# behaviour is defined by config the render was assembled from, which a
# completions request supplies in its body rather than in the tool arguments,
# so the tool can only run on a request that carries that config. The filtering
# it drives therefore removes it from what such a request is shown.
TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    SHOW: {
        "name": SHOW,
        "description": (
            "Reads one file and returns its contents. `path` is "
            "project-relative and attaches to `repo_name`, so it is resolved "
            "against that repository's directory and nothing else. `repo_name` "
            "must be one of the projects named in the repository section of "
            "the render; any other value is refused by name. Exactly one path "
            "per call. A path escaping the repository is refused rather than "
            "resolved, and a missing or unreadable file is reported as a "
            "stated failure rather than raised."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_name": {
                    "type": "string",
                    "description": (
                        "The repository the path attaches to. Must be one of "
                        "the projects the render named."
                    ),
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Project-relative path of the file to read. Resolved "
                        "against repo_name; must not be absolute and must not "
                        "contain '..'."
                    ),
                },
            },
            "required": ["repo_name", "path"],
            "additionalProperties": False,
        },
    },
    SECTION_EDIT: {
        "name": SECTION_EDIT,
        "description": (
            "Replaces the body of one named section of one rendered document. "
            "`doc_name` must be a document the render declared, and "
            "`section_header` must be one of the sections that document "
            "declares; any other value is refused, and the refusal names the "
            "sections that do exist. The document is resolved from the render, "
            "so no path or repository argument is taken. The section marker "
            "line lies outside the replacement region and must not be "
            "repeated in `content`: `content` is the body only. Empty content "
            "clears the section body rather than leaving a stray newline. "
            "Nothing is written unless the document, the section and the "
            "section's region all resolve."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_name": {
                    "type": "string",
                    "description": (
                        "The document to edit, as the render declared it."
                    ),
                },
                "section_header": {
                    "type": "string",
                    "description": (
                        "The section within that document to replace. Must be "
                        "one the document declares."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": (
                        "The replacement body. The section marker line is "
                        "excluded from the replacement region and must not be "
                        "repeated here."
                    ),
                },
            },
            "required": ["doc_name", "section_header", "content"],
            "additionalProperties": False,
        },
        "requires_context": True,
    },
    DOC_EDIT: {
        "name": DOC_EDIT,
        "description": (
            "Replaces one rendered document in full. `doc_name` must be a "
            "document the render declared; any other value is refused. The "
            "document is resolved from the render, so no path or repository "
            "argument is taken. The whole document is replaced: `content` is "
            "the complete new file, not a body and not an addition. Every "
            "section marker line the document needs must be present in "
            "`content`, because nothing is preserved and nothing is merged — "
            "the previous document is discarded. Use section_edit to change "
            "part of a document and keep the rest. Nothing is written unless "
            "the document resolves."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_name": {
                    "type": "string",
                    "description": (
                        "The document to replace, as the render declared it."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": (
                        "The complete new document, section markers included."
                    ),
                },
            },
            "required": ["doc_name", "content"],
            "additionalProperties": False,
        },
        "requires_context": True,
    },
    CREATE: {
        "name": CREATE,
        "description": (
            "Writes a new file. `repo_name` must be one of the projects the "
            "render names and `path` is project-relative, resolved against "
            "that repository: it must not be absolute and must not contain "
            "'..'. `create` refuses a path that already exists — use update to "
            "replace an existing file. `content` is the complete file, never a "
            "diff and never a snippet. The path need not be one the render "
            "declared: nothing declares a file that does not exist yet, and "
            "absence is the guard. Nothing is written unless the repository, "
            "the path and the absence all hold."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_name": {
                    "type": "string",
                    "description": (
                        "The repository the new file attaches to. Must be one "
                        "of the projects the render named."
                    ),
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Project-relative path of the file to create. Resolved "
                        "against repo_name; must not be absolute and must not "
                        "contain '..'. Need not be declared by the render — "
                        "absence is the guard."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": (
                        "The complete file contents. Not a diff."
                    ),
                },
            },
            "required": ["repo_name", "path", "content"],
            "additionalProperties": False,
        },
        "requires_context": True,
    },
    UPDATE: {
        "name": UPDATE,
        "description": (
            "Replaces an existing file in full. `repo_name` must be one of the "
            "projects the render names and `path` is project-relative, resolved "
            "against that repository: it must not be absolute and must not "
            "contain '..'. `update` refuses a path that does not exist — use "
            "create to make a new file. `content` is the complete file, never a "
            "diff and never a snippet: the existing contents are discarded, not "
            "merged. The path must be one the render declared as a repository "
            "file. Nothing is written unless the repository, the path and the "
            "presence all hold."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_name": {
                    "type": "string",
                    "description": (
                        "The repository the file attaches to. Must be one of "
                        "the projects the render named."
                    ),
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Project-relative path of the file to replace. Resolved "
                        "against repo_name; must not be absolute and must not "
                        "contain '..'. The path must already exist."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": (
                        "The complete replacement file contents. Not a diff."
                    ),
                },
            },
            "required": ["repo_name", "path", "content"],
            "additionalProperties": False,
        },
        "requires_context": True,
    },
    DELETE: {
        "name": DELETE,
        "description": (
            "Removes one file. `repo_name` must be one of the projects the "
            "render names and `path` is project-relative, resolved against that "
            "repository: it must not be absolute and must not contain '..'. "
            "`delete` refuses a path that does not exist, and takes no content "
            "argument. The path must be one the render declared as a repository "
            "file. Removal stops at the repository boundary: the repository "
            "directory itself is never removed, whatever it holds. Nothing is "
            "deleted unless the repository, the path and the presence all hold."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_name": {
                    "type": "string",
                    "description": (
                        "The repository the file attaches to. Must be one of "
                        "the projects the render named."
                    ),
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Project-relative path of the file to remove. Resolved "
                        "against repo_name; must not be absolute and must not "
                        "contain '..'. The path must already exist."
                    ),
                },
            },
            "required": ["repo_name", "path"],
            "additionalProperties": False,
        },
        "requires_context": True,
    },
    REPO_LIST: {
        "name": REPO_LIST,
        "description": (
            "Lists the repositories the render names — one entry each, with "
            "whether the path is a git repository and the current branch "
            "where it is readable, plus the working state git can report for "
            "it. A directory that is not a git repository is reported as such "
            "rather than refused. Takes no arguments. This is the way to "
            "ground a `repo_name` before passing one to the other repository "
            "tools."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    REPO_MANIFEST: {
        "name": REPO_MANIFEST,
        "description": (
            "Lists the file paths of one repository, so a path can be grounded "
            "before it is passed to `show`. `repo_name` is required and must be "
            "one of the projects the render names. `path` is optional and "
            "scopes the listing: omit it for the top level, which names "
            "directories with the number of files each holds rather than "
            "files, because a flat listing of a deep tree gives nothing to "
            "navigate by; supply it for the paths beneath that directory. "
            "Paths are relative to the repository directory, which is exactly "
            "what `show` takes. A fixed set of paths is excluded and the "
            "exclusion is stated in the output, so a filtered path is "
            "distinguishable from an absent one — and it is still readable by "
            "naming it, because `show` applies no exclusion of its own. Line "
            "counts are not computed: that costs a read per file."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_name": {
                    "type": "string",
                    "description": (
                        "The repository to list. Must be one of the projects "
                        "the render named."
                    ),
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Optional repository-relative directory to scope the "
                        "listing to. Omit it for the top level. Must not be "
                        "absolute and must not contain '..'."
                    ),
                },
            },
            "required": ["repo_name"],
            "additionalProperties": False,
        },
    },
    RUN_TESTS: {
        "name": RUN_TESTS,
        "description": (
            "Runs the repository's configured test command and reports its "
            "output. `repo_name` is required and must be one of the projects "
            "the render names, and it is the only argument: the command is "
            "operator configuration, not a model argument, and a "
            "model-supplied command would be an arbitrary-execution surface. "
            "There is no command to pass and none will be accepted. The run is "
            "bounded by a timeout, which is reported as such when it expires. "
            "A repository with no command configured is a stated reading "
            "rather than a refusal."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_name": {
                    "type": "string",
                    "description": (
                        "The repository whose configured test command is run."
                    ),
                },
            },
            "required": ["repo_name"],
            "additionalProperties": False,
        },
    },
    GIT_STATUS: {
        "name": GIT_STATUS,
        "description": (
            "Reads one repository's working state: the branch that is checked "
            "out, whether it is dirty, the presence of `main` and `dev`, how "
            "far `dev` is ahead of and behind `main`, and the changed and "
            "untracked paths. Takes no ref, because it describes whatever is "
            "checked out right now — a ref argument would describe a "
            "different thing and is refused. Read-only: nothing is applied."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_name": {
                    "type": "string",
                    "description": (
                        "The repository to read. Must be one of the projects "
                        "the render named."
                    ),
                },
            },
            "required": ["repo_name"],
            "additionalProperties": False,
        },
    },
    GIT_DIFF: {
        "name": GIT_DIFF,
        "description": (
            "Compares two refs in one repository and reports the paths that "
            "differ between them. `base` and `target` are the two refs "
            "compared, in that order, and both are required; each is resolved "
            "to a commit before anything is read. `patch` is optional and "
            "defaults to false, in which case only the changed paths are "
            "returned. A patch is capped and any truncation is stated in the "
            "output rather than applied silently. Read-only: nothing is "
            "applied."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_name": {
                    "type": "string",
                    "description": (
                        "The repository the two refs are compared in."
                    ),
                },
                "base": {
                    "type": "string",
                    "description": (
                        "The ref acted on as the base of the comparison — the "
                        "side the target is measured against."
                    ),
                },
                "target": {
                    "type": "string",
                    "description": (
                        "The ref measured against base."
                    ),
                },
                "patch": {
                    "type": "boolean",
                    "description": (
                        "Whether to include the diff body. Defaults to false."
                    ),
                },
            },
            "required": ["repo_name", "base", "target"],
            "additionalProperties": False,
        },
    },
    GIT_BRANCHES: {
        "name": GIT_BRANCHES,
        "description": (
            "Lists the local branches of one repository. `prefix` is optional "
            "and is a filter matched against branch names — not a ref to "
            "compare, and not a target. Local branches only: remote-tracking "
            "refs are not listed. Read-only: nothing is applied."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_name": {
                    "type": "string",
                    "description": (
                        "The repository whose local branches are listed."
                    ),
                },
                "prefix": {
                    "type": "string",
                    "description": (
                        "Optional filter: only branches whose name starts "
                        "with this are listed. Omit it to list every local "
                        "branch."
                    ),
                },
            },
            "required": ["repo_name"],
            "additionalProperties": False,
        },
    },
    GIT_CAN_MERGE: {
        "name": GIT_CAN_MERGE,
        "description": (
            "Predicts whether `child` would merge into `parent`. Both refs are "
            "required and are the two being compared: `parent` is the side "
            "receiving and `child` the side brought in, and the overlap is "
            "computed between each and their merge base. A prediction only — "
            "no merge is performed and nothing is applied. Read `hint` before "
            "trusting the result: an empty `conflicting_files` beside a "
            "non-empty hint means conflicts were not simulated, which is not "
            "the same as a clean merge."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_name": {
                    "type": "string",
                    "description": (
                        "The repository both refs belong to."
                    ),
                },
                "child": {
                    "type": "string",
                    "description": "The ref being brought in.",
                },
                "parent": {
                    "type": "string",
                    "description": "The ref that would receive it.",
                },
            },
            "required": ["repo_name", "child", "parent"],
            "additionalProperties": False,
        },
    },
    GIT_CAN_REBASE: {
        "name": GIT_CAN_REBASE,
        "description": (
            "Predicts whether `child` would rebase onto `parent`. Both refs are "
            "required and are the two being compared. The prediction is "
            "declined rather than approximated, and says so in `hint` on every "
            "call: a merge can be clean while its rebase conflicts and vice "
            "versa, so a merge-derived answer would mislead. No rebase is "
            "performed and nothing is applied."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_name": {
                    "type": "string",
                    "description": (
                        "The repository both refs belong to."
                    ),
                },
                "child": {
                    "type": "string",
                    "description": "The ref that would be replayed.",
                },
                "parent": {
                    "type": "string",
                    "description": "The ref replayed onto.",
                },
            },
            "required": ["repo_name", "child", "parent"],
            "additionalProperties": False,
        },
    },
}


def _declaration(schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": schema["name"],
            "description": schema["description"],
            "parameters": schema["parameters"],
        },
    }


def tool_definitions(names: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """The declaration list in the shape a completions request expects.

    ``names`` restricts the list; None means every declared tool. The filter
    exists because this list is what the model is told it may call, and a tool
    that refuses without a resolved request context would be advertised to a
    request that cannot supply one.
    """
    if names is None:
        return [_declaration(schema) for schema in TOOL_SCHEMAS.values()]
    return [
        _declaration(TOOL_SCHEMAS[name])
        for name in names
        if name in TOOL_SCHEMAS
    ]


def requires_context(name: str) -> bool:
    """Whether ``name`` can only run on a request carrying config context.

    An undeclared name is not context-dependent: the caller is filtering a list
    it is about to build, and a name it does not have cannot be refused on
    this ground.
    """
    schema = TOOL_SCHEMAS.get(name)
    return bool(schema) and bool(schema.get("requires_context", False))


def context_dependent_names() -> list[str]:
    """The declared tools that need a resolved request context."""
    return [name for name in TOOL_SCHEMAS if requires_context(name)]


def lookup(name: str) -> dict[str, Any] | None:
    """The stored declaration for ``name``, or None if it is not declared."""
    return TOOL_SCHEMAS.get(name)


def is_empty() -> bool:
    return not TOOL_SCHEMAS