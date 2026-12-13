import re

from backend.core import entities as e
from backend.stdlib import dataclass
from backend.core import engine_deps as d
from . import PromptContentShaper


TYPE_ORDER: list[type] = [
    e.RepoContentResolver,
    e.MultiDocResolver,
]


def _resolver_rank(r: e.Resolver) -> int:
    for i, cls in enumerate(TYPE_ORDER):
        if isinstance(r, cls):
            return i
    return len(TYPE_ORDER)


@dataclass
class PromptServiceImpl(d.PromptService):
    files: d.DiskPort

    def __post_init__(self) -> None:
        self.shaper: PromptContentShaper = PromptContentShaper()

    def render_from_entities(self, domain: e.Domain, prompt: e.Prompt) -> d.PromptRenderOutput:
        try:
            template = self.files.get_file_contents(e.ClankerAssets.layouts.PROMPT)
        except d.NoSuchFile as ex:
            raise e.CorruptClanker(f"Error loading template for '{prompt.render.template}': {ex}") from ex

        resolvers = self._collect_resolvers(domain, prompt)
        text, lines, chars = self._assemble_render(template, resolvers)
        return d.PromptRenderOutput(text=text, lines=lines, chars=chars)

    def generate_harness_reply(self, res: d.IngestApplyResult) -> d.IngestApplyResult:
        """Owns the expansion ledger and composes the reply onto the same result.

        Nothing else is touched: the result is mutated and returned as-is, carrying
        domain and prompt through whether or not a reply was built, because the
        frontend reads both off this response.
        """
        domain = res.domain
        prompt = res.prompt
        # A round may legitimately request shows with no entities in flight.
        if domain is None or prompt is None:
            return res

        catalogue = self._meta_catalogue(domain, prompt)
        ledger = prompt.expanded_paths
        seen: set[str] = set()
        added: list[str] = []

        for path in res.expanded:
            if path in seen:
                continue
            seen.add(path)

            in_catalogue = path in catalogue
            in_ledger = path in ledger

            if in_catalogue and not in_ledger:
                ledger.append(path)
                added.append(path)
            elif in_ledger and not in_catalogue:
                ledger.remove(path)

        test_blocks = []
        for test_node in res.run_tests:
            if getattr(test_node, "executed", False):
                test_output = getattr(test_node, "test_output", "")
                test_blocks.append(f"<test_output>\n{test_output}\n</test_output>")

        if not added and not test_blocks:
            return res

        blocks: list[str] = []
        for path in added:
            try:
                body = self.files.get_file_contents(f"{e.PathTokens.PUD}/{path}")
            except Exception as ex:
                body = f"[could not read file: {ex}]"
            blocks.append(e.Delims.FULL_FILE_BLOCK.format(path, body, path))

        res.harness_reply = "\n\n".join(blocks + test_blocks)
        return res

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
                self._dispatch(res)
                for res in res_list
            ]
            section_content = header + "\n\n" + "\n\n".join(fragments)
            render_parts.append(section_content)

        render = "\n\n\n".join(render_parts) + "\n"
        return render, len(render.splitlines()), len(render)

    def _dispatch(self, res: e.Resolver) -> str:
        match res:
            case e.MultiDocResolver():
                return self._res_multi_doc(res)[res.anchor]
            case e.RepoContentResolver():
                return self._res_repo_content(res)[res.anchor]

    def _res_multi_doc(self, resolver: e.MultiDocResolver) -> dict[str, str]:
        fragments = []
        for file_obj in resolver.files.files:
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

    def _res_repo_content(self, resolver: e.RepoContentResolver) -> dict[str, str]:
        blocks: list[str] = []

        for p in resolver.user_selected_files:
            try:
                content = self.files.get_file_contents(f"{e.PathTokens.PUD}/{p}").rstrip()
                blocks.append(self._format_full_file(p, content))
            except UnicodeDecodeError:
                pass

        for p in resolver.meta_files:
            try:
                content = self.files.get_file_contents(f"{e.PathTokens.PUD}/{p}")
                line_count = len(content.splitlines())
                blocks.append(
                    e.Delims.SELF_CLOSE_LOC_TMPL.format(verb="file_meta", path=p, loc=line_count)
                )
            except UnicodeDecodeError:
                pass

        return {resolver.anchor: "\n".join(blocks)}

    @staticmethod
    def _format_full_file(path: str, content: str) -> str:
        return e.Delims.FULL_FILE_BLOCK.format(path, content)