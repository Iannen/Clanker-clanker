import subprocess
from importlib import import_module

from backend.stdlib import dataclass, StrEnum, Any
from backend.core import entities as e
from backend.core import engine_deps as d
from backend.render_pipeline.content_shaper import PromptContentShaper, SectionGeometryError


@dataclass
class ExecutorServiceImpl(d.ExecutorService):
    files: d.DiskPort
    cfg_ingestor: d.ConfigParserPort

    def __post_init__(self):
        self.shaper = PromptContentShaper()

    def _get_config(self, config: StrEnum) -> e.Config | d.Missing | d.Malformed:
        try:
            raw_content = self.files.get_file_contents(config.value)
            return e.Config(config.name, config.value, self.cfg_ingestor.get_as_dict(raw_content))
        except d.NoSuchFile: return d.Missing(config.name, config.value)
        except d.ConfigParseError as ex: return d.Malformed(config.name, config.value, str(ex))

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

    @staticmethod
    def _prefix_path(path: str) -> str:
        if path.startswith(e.PathTokens.PUD) or path.startswith(e.PathTokens.SHARED):
            return path
        return f"{e.PathTokens.PUD}/{path}"

    @staticmethod
    def _regions_intersect(a: tuple[int, int], b: tuple[int, int]) -> bool:
        (s1, e1), (s2, e2) = a, b
        if s1 == e1 and s2 == e2:
            return s1 == s2
        if s1 == e1:
            return s1 >= s2 and s1 <= e2
        if s2 == e2:
            return s2 >= s1 and s2 <= e1
        return s1 < e2 and s2 < e1

    def _resolve_document_edit(self, tool_name: str, name: str, section: str | None, domain: e.Domain | None, prompt: e.Prompt | None):
        if domain is None or prompt is None:
            return f"{tool_name} '{name}': no domain/prompt context", None

        sources: list[list[e.Resolver]] = []
        if prompt.render.inherit_domain:
            sources.append(domain.resolvers)
        sources.append(prompt.render.resolvers)

        matches: list[e.File] = []
        for resolvers in sources:
            for res in resolvers:
                if isinstance(res, e.MultiDocResolver):
                    for f in res.files.files:
                        if f.name == name:
                            matches.append(f)
        if not matches:
            return f"{tool_name} '{name}': no matching MultiDocResolver file", None

        if section is None:
            whole = [f for f in matches if f.truncation_spec is None]
            if not whole:
                return (
                    f"{tool_name} '{name}': no whole-document target — every '{name}' entry "
                    f"declares a truncation spec; use section_edit",
                    None,
                )
            return None, whole[0]

        sectioned = [
            f for f in matches
            if f.truncation_spec is not None and f.truncation_spec.section == section
        ]
        if not sectioned:
            declared = sorted({
                f.truncation_spec.section
                for f in matches
                if f.truncation_spec is not None
            })
            if declared:
                return (
                    f"{tool_name} '{name}': section '{section}' does not match any declared section "
                    f"for '{name}' (declared: {', '.join(declared)})",
                    None,
                )
            return f"{tool_name} '{name}': '{name}' declares no sections", None
        if len(sectioned) > 1:
            return (
                f"{tool_name} '{name}': ambiguous target ({len(sectioned)} matches for section '{section}')",
                None,
            )
        return None, sectioned[0]

    def execute(self, domain: e.Domain | None, prompt: e.Prompt | None, tree: Any) -> d.CallResult:
        mod = import_module("backend.asset_ingestion.assistant_message_parser")
        
        shows = [node.path.strip() for node in tree.get(mod.Show)]
        creates = [(node.path.strip(), node.to_persist()) for node in tree.get(mod.Create)]
        updates = [(node.path.strip(), node.to_persist()) for node in tree.get(mod.Update)]
        deletes = [node.path.strip() for node in tree.get(mod.Delete)]
        
        run_tests = tree.get(mod.RunTests)
        
        cfg_res = self._get_config(e.PudAssets.Configs.configuration_file)
        test_cmd = ""
        if isinstance(cfg_res, e.Config):
            test_cmd = cfg_res.data.get("system", {}).get("test_command", "")
            
        for node in run_tests:
            node.test_cmd = test_cmd

        # Run tests early so they execute regardless of pre-flight failures
        for node in run_tests:
            if not node.test_cmd:
                node.executed = True
                node.test_output = "No test command configured."
                continue
            
            try:
                process = subprocess.run(
                    node.test_cmd,
                    shell=True,
                    capture_output=True,
                    text=True
                )
                output = process.stdout
                if process.stderr:
                    output += ("\n" if output else "") + process.stderr
                node.test_output = output
            except Exception as ex:
                node.test_output = f"Failed to run tests: {ex}"
            
            node.executed = True

        doc_edits: list[tuple[str, str | None, str]] = []
        for node in tree.get(mod.DocEdit):
            doc_edits.append((node.doc_name.strip(), None, node.to_persist()))
        for node in tree.get(mod.SectionEdit):
            doc_edits.append((node.doc_name.strip(), node.section_header.strip(), node.to_persist()))

        # Pre-flight: reject on parse errors
        if tree.errs:
            return d.CallResult(
                created=[], updated=[], deleted=[],
                missing_paths=[], unexpected_paths=[],
                parse_errors=[str(err) for err in tree.errs],
                run_tests=run_tests,
            )

        # Pre-flight: create paths must NOT exist
        unexpected_paths: list[str] = []
        for path, _ in creates:
            tokenized = self._prefix_path(path)
            try:
                self.files.get_file_contents(tokenized)
                unexpected_paths.append(path)
            except d.NoSuchFile:
                pass

        # Pre-flight: update paths must exist
        missing_paths: list[str] = []
        for path, _ in updates:
            tokenized = self._prefix_path(path)
            try:
                self.files.get_file_contents(tokenized)
            except d.NoSuchFile:
                missing_paths.append(path)

        # Pre-flight: delete paths must exist
        for path in deletes:
            tokenized = self._prefix_path(path)
            try:
                self.files.get_file_contents(tokenized)
            except d.NoSuchFile:
                missing_paths.append(path)

        # Pre-flight: document_edit work orders — resolve targets, then compute
        # every region against the original content (phase 1: validation only).
        document_edit_errors: list[str] = []
        raws: dict[str, str] = {}
        groups: dict[str, list[tuple[str, str, tuple[int, int], str]]] = {}

        for name, section, content in doc_edits:
            tool_name = "doc_edit" if section is None else "section_edit"
            err, file_obj = self._resolve_document_edit(tool_name, name, section, domain, prompt)
            if err is not None:
                document_edit_errors.append(err)
                continue
            try:
                raw = self.files.get_file_contents(file_obj.path)
            except Exception as ex:
                document_edit_errors.append(f"{tool_name} '{name}': cannot read file: {ex}")
                continue
            raws[file_obj.path] = raw

            if file_obj.truncation_spec is None:
                region = (0, len(raw))
            else:
                try:
                    region = self.shaper.section_offsets(raw, file_obj.truncation_spec)
                except SectionGeometryError as ex:
                    document_edit_errors.append(f"{tool_name} '{name}': {ex}")
                    continue

            groups.setdefault(file_obj.path, []).append((name, tool_name, region, content))

        # Phase 1: no two regions on one file may touch. Carried offsets make
        # intra-file ordering irrelevant, so overlap is rejected rather than detected later.
        for path, edits in groups.items():
            for i in range(len(edits)):
                for j in range(i + 1, len(edits)):
                    name_a, tool_a, region_a, _ = edits[i]
                    name_b, tool_b, region_b, _ = edits[j]
                    if self._regions_intersect(region_a, region_b):
                        document_edit_errors.append(
                            f"{tool_a} '{name_a}' and {tool_b} '{name_b}' overlap on '{path}': "
                            f"edits to one document must not touch the same region"
                        )

        if unexpected_paths or missing_paths or document_edit_errors:
            return d.CallResult(
                created=[], updated=[], deleted=[],
                missing_paths=missing_paths,
                unexpected_paths=unexpected_paths,
                parse_errors=[],
                document_edit_errors=document_edit_errors,
                run_tests=run_tests,
            )

        # Expansion ledger logic
        expanded = []
        if prompt is not None:
            catalogue = self._meta_catalogue(domain, prompt)
            ledger = prompt.expanded_paths
            seen: set[str] = set()
            added: list[str] = []

            for path in shows:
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
            expanded = added

        created: list[str] = []
        updated: list[str] = []
        deleted: list[str] = []
        document_edits_done: list[str] = []

        for path, content in creates:
            tokenized = self._prefix_path(path)
            try:
                self.files.write_file(tokenized, content)
                created.append(path)
            except Exception as ex:
                raise RuntimeError(f"Write failed for {path}: {ex}") from ex

        for path, content in updates:
            tokenized = self._prefix_path(path)
            try:
                self.files.write_file(tokenized, content)
                updated.append(path)
            except Exception as ex:
                raise RuntimeError(f"Update failed for {path}: {ex}") from ex

        for path in deletes:
            tokenized = self._prefix_path(path)
            try:
                self.files.delete_file(tokenized)
                deleted.append(path)
            except Exception as ex:
                raise RuntimeError(f"Delete failed for {path}: {ex}") from ex

        # Phase 2: splice against the phase-1 geometry, carrying growth so earlier
        # insertions shift later regions. Never re-split against mutated content.
        for path, edits in groups.items():
            temp = raws[path]
            shift = 0
            for name, tool_name, (start, end), content in sorted(edits, key=lambda item: item[2][0]):
                newcontent = content + "\n" if content else content
                start_off = start + shift
                end_off = end + shift
                temp = temp[:start_off] + newcontent + temp[end_off:]
                shift += len(newcontent) - (end - start)
            try:
                self.files.write_file(path, temp)
                document_edits_done.extend(name for name, _, _, _ in edits)
            except Exception as ex:
                raise RuntimeError(f"Document edit failed for {path}: {ex}") from ex

        return d.CallResult(
            created=created, updated=updated, deleted=deleted,
            missing_paths=[], unexpected_paths=[], parse_errors=[],
            expanded=expanded,
            document_edits=document_edits_done,
            document_edit_errors=[],
            run_tests=run_tests,
        )