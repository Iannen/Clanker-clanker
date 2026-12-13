from importlib import import_module

from backend.stdlib import dataclass, StrEnum
from backend.core import entities as e
from backend.core import engine_deps as d
from backend.render_pipeline.content_shaper import PromptContentShaper, SectionGeometryError

from . import ErrorCollector, ItemClassifier, Assembler, ClassificationResult
from .extractors.map_extractor2 import Numap


@dataclass
class IngestionServiceImpl(d.IngestionService):
    files: d.DiskPort
    cfg_ingestor: d.ConfigParserPort

    def __post_init__(self) -> None:
        self.shaper = PromptContentShaper()

    def _get_asset_pack(self, token: str, roots: list[str] | None = None) -> e.AssetPack | d.Missing:
        try: return e.AssetPack(token, self.files.get_dir_manifest(token, roots))
        except d.NoSuchFile: return d.Missing(token, roots)

    def _get_config(self, config: StrEnum) -> e.Config | d.Missing | d.Malformed:
        try:
            raw_content = self.files.get_file_contents(config.value)
            return e.Config(config.name, config.value, self.cfg_ingestor.get_as_dict(raw_content))
        except d.NoSuchFile: return d.Missing(config.name, config.value)
        except d.ConfigParseError as ex: return d.Malformed(config.name, config.value, str(ex))

    def _get_file_req(self, filereq: StrEnum) -> e.Filereq | e.Missing | e.Filereq:
        try: return e.Filereq(filereq.name, filereq.value, self.files.get_file_contents(filereq.value))
        except IsADirectoryError: return e.Filereq(filereq.name, filereq.value, "")
        except d.NoSuchFile: return d.Missing(filereq.name, filereq.value)

    def get_runtime_config(self) -> d.BootResult:
        ec = ErrorCollector()
        clank_classifier = ItemClassifier(ec)
        pud_classifier = ItemClassifier(ec)

        for req in [*e.ClankerAssets.templates, *e.ClankerAssets.layouts]: clank_classifier.classify(self._get_file_req(req))
        for req in [*e.PudAssets.Directories, *e.PudAssets.Files, *e.PudAssets.Documentation]: pud_classifier.classify(self._get_file_req(req))

        assembler = Assembler(
            ec,
            clank_classifier.classify(self._get_config(e.ClankerAssets.Configs.shared_cfg)),
            clank_classifier.classify(self._get_config(e.ClankerAssets.Configs.sys_cfg)),
            clank_classifier.classify(self._get_asset_pack(e.PathTokens.SHARED, ["content/a_lib"])),
            pud_classifier.classify(self._get_config(e.PudAssets.Configs.configuration_file)),
            pud_classifier.classify(self._get_asset_pack(e.PathTokens.PUD, [".clanker"])),
            pud_classifier.classify(self._get_asset_pack(e.PathTokens.PUD)),
        )
        clank_classifier.complain()
        pud_result = pud_classifier.evaluate()
        if pud_result is ClassificationResult.MIXED: pud_classifier.complain()
        shared_doms, pud_doms = assembler.assemble(pud_result)

        if ec.has_crits():
            return d.BootResult(type=d.BootResultType.TERMINATE, shared_domains=[], pud_domains=[], report=ec)
        if pud_result is ClassificationResult.ALL_PRESENT:
            return d.BootResult(type=d.BootResultType.START, shared_domains=shared_doms, pud_domains=pud_doms, report=ec)
        if pud_result is ClassificationResult.NONE_PRESENT:
            return d.BootResult(type=d.BootResultType.CLANKERIZE, shared_domains=[], pud_domains=[], report=ec)

    def initialize_workspace(self) -> d.BootResult:
        if self.files.is_cwd_script_dir():
            raise e.CorruptClanker("Clanker repository initialized is beyond scope of app.")
        for dir_path in e.RepoContract.DIRS_TO_CREATE:
            self.files.create_dir(dir_path)

        for from_path, to_path in e.RepoContract.MAPPINGS:
            self.files.copy_file(from_path=from_path, to_path=to_path)
        return self.get_runtime_config()

    def process_message(self, body: dict) -> d.IngestApplyResult:
        """Wire entry point: owns the flat {content, domain, prompt} contract.

        'content' is required; 'domain' and 'prompt' are supplied together or not
        at all. Deserialization happens here so nothing above this layer has to
        know the shape of the entities.
        """
        if not isinstance(body, dict):
            raise ValueError("Expected a dict")
        if "content" not in body:
            raise ValueError("Missing 'content' key")

        raw_domain = body.get("domain")
        raw_prompt = body.get("prompt")
        if (raw_domain is None) != (raw_prompt is None):
            raise ValueError("'domain' and 'prompt' must be supplied together")

        domain: e.Domain | None = None
        prompt: e.Prompt | None = None
        if raw_domain is not None and raw_prompt is not None:
            domain, prompt = self.deserialize_domain_prompt(body)

        return self.apply_file_changes(body["content"], domain=domain, prompt=prompt)

    def apply_file_changes(self, raw_text: str, domain: e.Domain | None = None, prompt: e.Prompt | None = None) -> d.IngestApplyResult:
        mod = import_module("backend.asset_ingestion.assistant_message_parser")
        tree = mod.ParseResult.from_text(raw_text)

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

        doc_edits: list[tuple[str, str | None, str]] = []
        for node in tree.get(mod.DocEdit):
            doc_edits.append((node.doc_name.strip(), None, node.to_persist()))
        for node in tree.get(mod.SectionEdit):
            doc_edits.append((node.doc_name.strip(), node.section_header.strip(), node.to_persist()))

        # Pre-flight: reject on parse errors
        if tree.errs:
            return d.IngestApplyResult(
                created=[], updated=[], deleted=[],
                missing_paths=[], unexpected_paths=[],
                parse_errors=[str(err) for err in tree.errs],
                expanded=[],
                document_edits=[], document_edit_errors=[],
                run_tests=run_tests,
                domain=domain, prompt=prompt,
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

        # Every pre-flight failure reports no expansions: the ledger is only ever
        # told about paths the model actually received as file bodies.
        if unexpected_paths or missing_paths or document_edit_errors:
            return d.IngestApplyResult(
                created=[], updated=[], deleted=[],
                missing_paths=missing_paths,
                unexpected_paths=unexpected_paths,
                parse_errors=[],
                expanded=[],
                document_edits=[],
                document_edit_errors=document_edit_errors,
                run_tests=run_tests,
                domain=domain, prompt=prompt,
            )

        # All checks passed – perform disk operations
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

        # The apply path composes no reply and touches no ledger.
        return d.IngestApplyResult(
            created=created, updated=updated, deleted=deleted,
            missing_paths=[], unexpected_paths=[], parse_errors=[],
            expanded=shows,
            document_edits=document_edits_done,
            document_edit_errors=[],
            run_tests=run_tests,
            domain=domain,
            prompt=prompt,
        )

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

    def deserialize_domain_prompt(self, data: dict) -> tuple[e.Domain, e.Prompt]:
        if not isinstance(data, dict):
            raise ValueError("Expected a dict")
        if "domain" not in data:
            raise ValueError("Missing 'domain' key")
        if "prompt" not in data:
            raise ValueError("Missing 'prompt' key")

        ec = ErrorCollector()
        numap = Numap(ec)

        domain = numap.get_parser(e.Domain).parse(None, data["domain"], numap)
        prompt = numap.get_parser(e.Prompt).parse(None, data["prompt"], numap)

        if domain is None or prompt is None:
            raise ValueError(f"Domain/prompt parse failed: {ec.get_all_complaints()}")

        return domain, prompt

    @staticmethod
    def _prefix_path(path: str) -> str:
        if path.startswith(e.PathTokens.PUD) or path.startswith(e.PathTokens.SHARED):
            return path
        return f"{e.PathTokens.PUD}/{path}"