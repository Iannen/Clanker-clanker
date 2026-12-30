from __future__ import annotations

from typing import Any

from backend.core import engine_deps
from backend.tooling import tool_registry


NO_ADAPTER = (
    "no disk adapter is bound to the tool channel, so there is no tree to "
    "scope a path against"
)

NO_HOME = (
    "the agent declares no home, so no path-taking call can be scoped: home is "
    "the single root of an agent's fileset"
)


def _walk(adapter: Any, home: str) -> list[str]:
    return sorted(adapter.get_dir_manifest(home, None))


def _resolve_fileset_paths(fileset: Any, available_paths: list[str]) -> list[str]:
    resolved: set[str] = set()
    for inc in fileset.includes:
        for p in available_paths:
            if p.startswith(inc.value):
                resolved.add(p)
    if fileset.excludes:
        for exc in fileset.excludes:
            for p in available_paths:
                if p.startswith(exc.value):
                    resolved.discard(p)
    return sorted(resolved)


def permitted_paths(agent: Any, adapter: Any) -> list[str]:
    """Every path this agent may name, as repo-first paths relative to home.

    Raises on a home that cannot be walked; `scope_refusal` is the caller that
    turns that into a stated refusal.
    """
    home = str(getattr(agent, "home", "") or "")
    walked = _walk(adapter, home)
    fileset = getattr(agent, "fileset", None)
    if fileset is None:
        return walked
    return _resolve_fileset_paths(fileset, walked)


def _permits(joined: str, allowed: list[str]) -> bool:
    """Whether a supplied path names something the agent may read.

    The permitted set is files only by construction, so a directory is never a
    member and the ancestry arm is what lets one through: the target is
    permitted when some permitted file lies beneath it. The arm compares
    `joined` plus a trailing slash rather than a bare prefix, because the walk
    resolves includes with no separator check of its own and a bare prefix
    would read `alpha-evil` as inside `alpha`.
    """
    if joined in allowed:
        return True
    beneath = joined.rstrip("/") + "/"
    return any(path.startswith(beneath) for path in allowed)


def _parent_of(joined: str) -> str | None:
    """The directory a joined path names, or None when it names no directory.

    The trailing separators are trimmed first, so a target supplied with a
    trailing slash measures the same directory as the same target without one.
    """
    trimmed = joined.rstrip("/")
    head, separator, _tail = trimmed.rpartition("/")
    if not separator:
        return None
    return head


def _excluded_target(agent: Any, joined: str) -> bool:
    """Whether an exclude names this exact path or a directory above it.

    The walk has already discarded every excluded path from the set it
    returns, so an exclude cannot be recovered from `permitted_paths` afterwards:
    a target named by an exclude and a target that simply does not exist both
    arrive as an absent member, and only the declaration still tells them apart.
    That is why this reads `fileset.excludes` directly.

    The comparison is separator-aware, matching `_permits` rather than the bare
    prefix the walk uses: an exclude names either the path itself or a directory
    the path sits in, and a bare prefix would read `alpha/content-bak` as inside
    `alpha/content`.
    """
    fileset = getattr(agent, "fileset", None)
    if fileset is None:
        return False
    for exc in getattr(fileset, "excludes", None) or []:
        value = getattr(exc, "value", None)
        if value is None:
            continue
        value = str(value).rstrip("/")
        if not value:
            continue
        if joined == value or joined.startswith(value + "/"):
            return True
    return False


def _declared_path(name: str, arguments: dict) -> tuple[Any, bool]:
    schema = tool_registry.lookup(name)
    if schema is None:
        return None, False
    if "path" not in schema["parameters"]["properties"]:
        return None, False
    return arguments.get("path"), True


def scope_refusal(
    agent: Any,
    adapter: Any,
    name: str,
    arguments: dict | None,
) -> str | None:
    """Why a path-taking call is refused, or None when the call proceeds.

    Only tools whose declaration carries a `path` are checked. The join into
    the repo-first shape is `f"{repo_name}/{path}"`, matching the walk, so both
    sides are in one shape and neither is stripped.
    """
    if agent is None:
        return None

    supplied, carries_path = _declared_path(name, arguments or {})
    if not carries_path:
        return None

    if not isinstance(supplied, str) or not supplied.strip():
        return None

    # Ungated when no repo_name is supplied, because a call that names no
    # repository names no repo-relative path either. That is safe only while
    # every tool declaring `path` also requires `repo_name` and resolves the
    # path against it: a home-rooted tool taking `path` would be ungated here
    # entirely, and this guard would silently inherit that hole.
    repo_name = (arguments or {}).get("repo_name")
    if not isinstance(repo_name, str) or not repo_name.strip():
        return None

    if adapter is None:
        return NO_ADAPTER

    home = str(getattr(agent, "home", "") or "")
    if not home.strip():
        return NO_HOME

    joined = f"{repo_name.strip()}/{supplied.strip()}"

    try:
        allowed = permitted_paths(agent, adapter)
    except engine_deps.InvalidPathToken:
        return (
            f"the agent's home '{home}' carries no recognized path token, so "
            f"the tree it names cannot be walked and '{joined}' cannot be "
            "permitted"
        )
    except engine_deps.NoSuchFile:
        return (
            f"the agent's home '{home}' does not exist, so no path can be "
            f"permitted and '{joined}' is refused"
        )
    except engine_deps.FileAccessError:
        return (
            f"the agent's home '{home}' could not be read, so no path can be "
            f"permitted and '{joined}' is refused"
        )

    if _permits(joined, allowed):
        return None

    # A create target is a file that does not exist yet, and the permitted set
    # is files only by construction, so the target can be neither a member nor
    # the holder of files beneath it: neither arm above can ever admit one. The
    # parent is measured instead, on the tool name already resolved above.
    if name == tool_registry.CREATE:
        parent = _parent_of(joined)
        if parent is None:
            return None
        if not _permits(parent, allowed):
            return (
                f"create cannot write '{joined}': its parent directory "
                f"'{parent}' holds no permitted file for this agent. Home "
                f"'{home}' with this agent's fileset permits {len(allowed)} "
                f"{'path' if len(allowed) == 1 else 'paths'}, and none of them "
                f"lies beneath '{parent}'"
            )
        if _excluded_target(agent, joined):
            return (
                f"create cannot write '{joined}': this agent's fileset "
                f"excludes it, although its parent directory '{parent}' does "
                f"hold permitted files"
            )
        return None

    return (
        f"path '{joined}' is not readable by this agent: no permitted file "
        f"lies beneath it. Home '{home}' with this agent's fileset permits "
        f"{len(allowed)} "
        f"{'path' if len(allowed) == 1 else 'paths'}, and none of them is "
        f"'{joined}' or a file beneath it"
    )