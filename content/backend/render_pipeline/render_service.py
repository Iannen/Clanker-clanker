import re
from importlib import import_module

from backend.core import entities as e
from backend.stdlib import dataclass
from backend.core import engine_deps as d
from . import PromptContentShaper

mod = import_module("backend.asset_ingestion.assistant_message_parser")


TYPE_ORDER: list[type] = [
    e.RepoContentResolver,
    e.MultiDocResolver,
]


# Caps on how much a single read may put into the harness reply. A diff patch in
# particular can be arbitrarily large, and an uncapped one is a context blow-up
# rather than a useful answer. Truncation is always stated in the output, never
# applied silently.
MAX_LISTED_FILES = 60
MAX_PATCH_LINES = 400


def _resolver_rank(r: e.Resolver) -> int:
    for i, cls in enumerate(TYPE_ORDER):
        if isinstance(r, cls):
            return i
    return len(TYPE_ORDER)


def _to_snake_case(name: str) -> str:
    s1 = re.sub(r'(.)([A-Z][a-z]+)', r'\1_\2', name)
    return re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', s1).lower()


def _git_tool_name(node) -> str:
    return _to_snake_case(type(node).__name__)


def _list_or_none(items: tuple[str, ...], cap: int = MAX_LISTED_FILES) -> list[str]:
    """Render a path tuple, saying so when it was capped."""
    listed = list(items[:cap])
    if len(items) > cap:
        listed.append(f"… and {len(items) - cap} more")
    return listed


def _format_paths(label: str, items: tuple[str, ...]) -> str:
    return f"{label}: {', '.join(_list_or_none(items))}" if items else f"{label}: (none)"


def _format_git_failure(node) -> str:
    """A read that did not produce a result.

    Busy is reported separately and without retry: the executor did not retry, and
    saying so prevents the model from reading the absence of an answer as a clean
    reading.
    """
    lines = [f"{_git_tool_name(node)}: {node.error}"]
    if node.busy:
        lines.append(
            "another operation appears to hold this repository. The read was not retried, "
            "so this is not a reading of the repository — re-issue the call once the other "
            "operation has finished."
        )
    if node.hint:
        lines.append(f"note: {node.hint}")
    return "\n".join(lines)


def _format_git_status(node) -> str:
    status = node.git_result
    lines = [f"<{_git_tool_name(node)}>"]
    lines.append(f"branch: {status.current_branch if status.current_branch else '(detached head)'}")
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
    lines.append(f"</{_git_tool_name(node)}>")
    return "\n".join(lines)


def _format_git_branches(node) -> str:
    names = node.git_result
    lines = [f"<{_git_tool_name(node)}>"]
    if names:
        lines.append(_format_paths("branches", names))
    else:
        lines.append("branches: (none) — no local branches match, or the repository has no commits yet")
    lines.append(f"</{_git_tool_name(node)}>")
    return "\n".join(lines)


def _format_git_diff(node) -> str:
    report = node.git_result
    tool = _git_tool_name(node)
    lines = [f"<{tool}>"]
    # base and target are echoed as the caller supplied them, not as resolved SHAs,
    # so the reply is checkable against what was asked for.
    lines.append(f"base: {report.base}")
    lines.append(f"target: {report.target}")
    lines.append(_format_paths("changed_files", report.files))
    if report.patch is not None:
        patch_lines = report.patch.splitlines()
        shown = patch_lines[:MAX_PATCH_LINES]
        lines.append("patch:")
        lines.extend(shown)
        if len(patch_lines) > MAX_PATCH_LINES:
            lines.append(f"… patch truncated: {len(patch_lines) - MAX_PATCH_LINES} of {len(patch_lines)} lines omitted")
    else:
        lines.append("patch: (not requested — set patch=\"true\" for the full diff)")
    lines.append(f"</{tool}>")
    return "\n".join(lines)


def _format_git_preflight(node) -> str:
    """Format a merge or rebase prediction.

    Three things must survive into the text. can_apply is a recommendation and is
    true on every return path, so it cannot be presented as a gate on its own.
    An empty conflicting_files next to a hint means conflicts were never simulated,
    which is the opposite of a clean reading and must never be phrased as one. And
    the prediction applied nothing, which the tag name alone does not say.
    """
    report = node.git_result
    tool = _git_tool_name(node)
    lines = [f"<{tool}>"]
    lines.append(
        "prediction only: this call reads git state and applies nothing — "
        "no merge and no rebase was performed"
    )
    lines.append(
        f"can_apply: {report.can_apply} "
        "(recommendation, not a guarantee; conflicting_files and the note below must also be read)"
    )

    if report.conflicting_files:
        lines.append(_format_paths("conflicting_files", report.conflicting_files))
    elif report.hint is not None:
        lines.append(
            "conflicting_files: not determined — conflicts were not simulated, so an empty "
            "list here is not a clean result"
        )
    else:
        lines.append(
            "conflicting_files: (none predicted from a simulated merge; nothing was applied)"
        )

    if report.overlapping_files:
        lines.append(_format_paths("overlapping_files", report.overlapping_files))
    if report.hint is not None:
        lines.append(f"note: {report.hint}")

    lines.append(f"</{tool}>")
    return "\n".join(lines)


@dataclass
class PromptServiceImpl(d.PromptService):
    files: d.DiskPort

    def __post_init__(self) -> None:
        self.shaper: PromptContentShaper = PromptContentShaper()

    def render_from_entities(self, repo_name: str, domain: e.Domain, prompt: e.Prompt) -> d.PromptRenderOutput:
        try:
            template = self.files.get_file_contents(e.ClankerAssets.layouts.PROMPT)
        except d.NoSuchFile as ex:
            raise e.CorruptClanker(f"Error loading template for '{prompt.render.template}': {ex}") from ex

        resolvers = self._collect_resolvers(domain, prompt)
        text, lines, chars = self._assemble_render(template, resolvers, repo_name)
        return d.PromptRenderOutput(text=text, lines=lines, chars=chars)

    def generate_harness_reply(self, repo_name: str, res: d.CallResult) -> str | None:
        parts: list[str] = []

        for err in res.errors:
            match err:
                case mod.PathNotInMetaError(node=n):
                    tool_class = _to_snake_case(type(n).__name__)
                    parts.append(f"{tool_class} '{n.path}': path not in permitted meta set")
                case mod.WrongToolCallError(node=n):
                    tool_class = _to_snake_case(type(n).__name__)
                    match n:
                        case mod.Create():
                            reason = "path already exists (create target)"
                        case mod.Update():
                            reason = "path does not exist"
                        case mod.Delete():
                            reason = "path does not exist"
                        case mod.Show():
                            reason = "missing on disk"
                        case _:
                            reason = "invalid operation"
                    parts.append(f"{tool_class} '{n.path}': {reason}")
                case mod.UnclosedTagError() as err:
                    parts.append(str(err))
                case str() as s:
                    parts.append(s)

        for node in res.valids:
            match node:
                case mod.Show():
                    path = node.path.strip()
                    try:
                        resolved_path = f"{e.PathTokens.PROJECTS}/{repo_name}/{path}"
                        body = self.files.get_file_contents(resolved_path)
                        parts.append(e.Delims.FULL_FILE_BLOCK.format(path, body, path))
                    except Exception as ex:
                        parts.append(f"[could not read file: {ex}]")
                case mod.RunTests():
                    test_output = getattr(node, "test_output", "")
                    parts.append(f"<test_output>\n{test_output}\n</test_output>")
                case mod.Create():
                    parts.append(f"create '{node.path}': file successfully created.")
                case mod.Update():
                    parts.append(f"update '{node.path}': file successfully updated.")
                case mod.Delete():
                    parts.append(f"delete '{node.path}': file successfully deleted.")
                case mod.DocEdit():
                    parts.append(f"doc_edit '{node.doc_name}': document successfully edited.")
                case mod.SectionEdit():
                    parts.append(f"section_edit '{node.doc_name}' (section '{node.section_header}'): section successfully edited.")
                case mod.GitReadNode():
                    if node.error is not None:
                        parts.append(_format_git_failure(node))
                    elif not node.executed:
                        parts.append(f"{_git_tool_name(node)}: the read was not executed.")
                    else:
                        match node:
                            case mod.GitStatus():
                                parts.append(_format_git_status(node))
                            case mod.GitBranches():
                                parts.append(_format_git_branches(node))
                            case mod.GitDiff():
                                parts.append(_format_git_diff(node))
                            case mod.GitCanMerge() | mod.GitCanRebase():
                                parts.append(_format_git_preflight(node))
                            case _:
                                parts.append(f"{_git_tool_name(node)}: read completed.")

        for node in res.no_ops:
            match node:
                case mod.Show():
                    parts.append(f"show '{node.path}': file unchanged, no new content provided.")

        if not parts:
            return None

        return "\n\n".join(parts)

    def _collect_resolvers(self, domain: e.Domain | None, prompt: e.Prompt | None) -> list[e.Resolver]:
        if prompt is None:
            return []
        resolvers: list[e.Resolver] = []
        if prompt.render.inherit_domain and domain is not None:
            resolvers.extend(domain.resolvers)
        resolvers.extend(prompt.render.resolvers)
        return resolvers

    def _meta_catalogue(self, domain: e.Domain | None, prompt: e.Prompt | None) -> set[str]:
        catalogue: set[str] = set()
        for resolver in self._collect_resolvers(domain, prompt):
            if isinstance(resolver, e.RepoContentResolver):
                catalogue.update(resolver.meta_files)
        return catalogue

    def _assemble_render(
        self,
        template: str,
        resolvers: list[e.Resolver],
        repo_name: str,
    ) -> tuple[str, int, int]:
        section_pattern = re.compile(r"§([^§]+)§")
        section_names = [m.group(1).strip() for m in section_pattern.finditer(template)]
        sections: dict[str, list[e.Resolver]] = {name: [] for name in section_names}

        for res in resolvers:
            if res.anchor not in sections:
                raise e.CorruptClanker(f"Resolver anchor '{res.anchor}' has no matching section in layout")
            sections[res.anchor].append(res)

        sections = {k: v for k, v in sections.items() if v}

        for key in sections:
            sections[key].sort(key=_resolver_rank)

        render_parts: list[str] = []
        for section_name, res_list in sections.items():
            header = e.Delims.SECTION_HEADER.format(section_name)
            fragments = [
                self._dispatch(res, repo_name)
                for res in res_list
            ]
            section_content = header + "\n\n" + "\n\n".join(fragments)
            render_parts.append(section_content)

        render = "\n\n\n".join(render_parts) + "\n"
        return render, len(render.splitlines()), len(render)

    def _dispatch(self, res: e.Resolver, repo_name: str) -> str:
        match res:
            case e.MultiDocResolver():
                return self._res_multi_doc(res, repo_name)[res.anchor]
            case e.RepoContentResolver():
                return self._res_repo_content(res, repo_name)[res.anchor]

    def _res_multi_doc(self, resolver: e.MultiDocResolver, repo_name: str) -> dict[str, str]:
        fragments = []
        for file_obj in resolver.files.files:
            # File.path is always fully tokenized: FilelistValidator2._resolve_and_collect_collisions
            # builds it as f"{pack.token}/{path_str}" and assigns it directly.
            raw_content = self.files.get_file_contents(file_obj.path)
            content = self.shaper.process(raw_content, file_obj)
            spec = file_obj.truncation_spec
            if spec is None:
                fragments.append(
                    e.Delims.DOC_BLOCK.format(file_obj.name, content, file_obj.name)
                )
            else:
                fragments.append(
                    e.Delims.DOC_SECTION_BLOCK.format(file_obj.name, spec.section, content, file_obj.name, spec.section)
                )

        return {resolver.anchor: "\n\n".join(fragments)}

    def _res_repo_content(self, resolver: e.RepoContentResolver, repo_name: str) -> dict[str, str]:
        # The name goes first, so a model that reads the repository section can
        # see which project it is looking at. Nothing new is fetched: this is the
        # same repo_name the paths below are built from, and the MCP `show` tool
        # takes the repository as a model-supplied argument that has to be
        # grounded in something the model can read.
        fragments = [f"repository: {repo_name}"]
        projects_base = f"{e.PathTokens.PROJECTS}/{repo_name}"

        for p in resolver.user_selected_files:
            try:
                content = self.files.get_file_contents(f"{projects_base}/{p}").rstrip()
                fragments.append(self._format_full_file(p, content))
            except UnicodeDecodeError:
                pass

        for p in resolver.meta_files:
            try:
                content = self.files.get_file_contents(f"{projects_base}/{p}")
                line_count = len(content.splitlines())
                fragments.append(
                    e.Delims.SELF_CLOSE_LOC_TMPL.format(verb="file_meta", path=p, loc=line_count)
                )
            except UnicodeDecodeError:
                pass

        return {resolver.anchor: "\n".join(fragments)}

    @staticmethod
    def _format_full_file(path: str, content: str) -> str:
        return e.Delims.FULL_FILE_BLOCK.format(path, content, path)