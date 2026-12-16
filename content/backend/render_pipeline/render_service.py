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


def _resolver_rank(r: e.Resolver) -> int:
    for i, cls in enumerate(TYPE_ORDER):
        if isinstance(r, cls):
            return i
    return len(TYPE_ORDER)


def _to_snake_case(name: str) -> str:
    s1 = re.sub(r'(.)([A-Z][a-z]+)', r'\1_\2', name)
    return re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', s1).lower()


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
        projects_base = f"{e.PathTokens.PROJECTS}/{repo_name}"
        for file_obj in resolver.files.files:
            path = file_obj.path
            if not path.startswith(e.PathTokens.SHARED) and not path.startswith(e.PathTokens.PROJECTS):
                path = f"{projects_base}/{path}"
            
            raw_content = self.files.get_file_contents(path)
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
        blocks: list[str] = []
        projects_base = f"{e.PathTokens.PROJECTS}/{repo_name}"

        for p in resolver.user_selected_files:
            try:
                content = self.files.get_file_contents(f"{projects_base}/{p}").rstrip()
                blocks.append(self._format_full_file(p, content))
            except UnicodeDecodeError:
                pass

        for p in resolver.meta_files:
            try:
                content = self.files.get_file_contents(f"{projects_base}/{p}")
                line_count = len(content.splitlines())
                blocks.append(
                    e.Delims.SELF_CLOSE_LOC_TMPL.format(verb="file_meta", path=p, loc=line_count)
                )
            except UnicodeDecodeError:
                pass

        return {resolver.anchor: "\n".join(blocks)}

    @staticmethod
    def _format_full_file(path: str, content: str) -> str:
        return e.Delims.FULL_FILE_BLOCK.format(path, content, path)