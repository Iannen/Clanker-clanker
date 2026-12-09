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

    def apply_file_changes(self, raw_text: str, domain: e.Domain | None = None, prompt: e.Prompt | None = None) -> d.IngestApplyResult:
        mod = import_module("backend.asset_ingestion.assistant_message_parser")
        tree = mod.ParseResult.from_text(raw_text)

        shows = [node.path.strip() for node in tree.get(mod.Show)]
        creates = [(node.path.strip(), node.to_persist()) for node in tree.get(mod.Create)]
        updates = [(node.path.strip(), node.to_persist()) for node in tree.get(mod.Update)]
        deletes = [node.path.strip() for node in tree.get(mod.Delete)]

        doc_edits: list[tuple[str, str | None, str]] = []
        for node in tree.get(mod.DocumentEdit):
            doc_edits.append((node.name.strip(), None, node.to_persist()))
        for node in tree.get(mod.DocumentEditSectioned):
            doc_edits.append((node.name.strip(), node.section.strip(), node.to_persist()))

        # Pre-flight: reject on parse errors
        if tree.errs:
            return d.IngestApplyResult(
                created=[], updated=[], deleted=[],
                missing_paths=[], unexpected_paths=[],
                parse_errors=[str(err) for err in tree.errs],
                expanded=shows,
                document_edits=[], document_edit_errors=[],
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
        groups: dict[str, list[tuple[str, tuple[int, int], str]]] = {}

        for name, section, content in doc_edits:
            err, file_obj = self._resolve_document_edit(name, section, domain, prompt)
            if err is not None:
                document_edit_errors.append(err)
                continue
            try:
                raw = self.files.get_file_contents(file_obj.path)
            except Exception as ex:
                document_edit_errors.append(f"Document edit '{name}': cannot read file: {ex}")
                continue
            raws[file_obj.path] = raw

            if file_obj.truncation_spec is None:
                region = (0, len(raw))
            else:
                try:
                    region = self.shaper.section_offsets(raw, file_obj.truncation_spec)
                except SectionGeometryError as ex:
                    document_edit_errors.append(f"Document edit '{name}': {ex}")
                    continue

            groups.setdefault(file_obj.path, []).append((name, region, content))

        # Phase 1: no two regions on one file may touch. Carried offsets make
        # intra-file ordering irrelevant, so overlap is rejected rather than detected later.
        for path, edits in groups.items():
            for i in range(len(edits)):
                for j in range(i + 1, len(edits)):
                    name_a, region_a, _ = edits[i]
                    name_b, region_b, _ = edits[j]
                    if self._regions_intersect(region_a, region_b):
                        document_edit_errors.append(
                            f"Document edit '{name_a}' and '{name_b}' overlap on '{path}': "
                            f"edits to one document must not touch the same region"
                        )

        if unexpected_paths or missing_paths or document_edit_errors:
            return d.IngestApplyResult(
                created=[], updated=[], deleted=[],
                missing_paths=missing_paths,
                unexpected_paths=unexpected_paths,
                parse_errors=[],
                expanded=shows,
                document_edits=[],
                document_edit_errors=document_edit_errors,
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
            for name, (start, end), content in sorted(edits, key=lambda item: item[1][0]):
                newcontent = content + "\n" if content else content
                start_off = start + shift
                end_off = end + shift
                temp = temp[:start_off] + newcontent + temp[end_off:]
                shift += len(newcontent) - (end - start)
            try:
                self.files.write_file(path, temp)
                document_edits_done.extend(name for name, _, _ in edits)
            except Exception as ex:
                raise RuntimeError(f"Document edit failed for {path}: {ex}") from ex

        harness_reply = self._apply_expansions(shows, domain, prompt)

        return d.IngestApplyResult(
            created=created, updated=updated, deleted=deleted,
            missing_paths=[], unexpected_paths=[], parse_errors=[],
            expanded=shows,
            document_edits=document_edits_done,
            document_edit_errors=[],
            harness_reply=harness_reply,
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
        for res in self._collect_resolvers(domain, prompt):
            if isinstance(res, e.RepoContentResolver):
                catalogue.update(res.meta_files)
        return catalogue

    def _apply_expansions(self, requested: list[str], domain: e.Domain | None, prompt: e.Prompt | None) -> str | None:
        if domain is None or prompt is None:
            return None

        catalogue = self._meta_catalogue(domain, prompt)
        ledger = prompt.expanded_paths
        seen: set[str] = set()
        added: list[str] = []

        for path in requested:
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

        if not added:
            return None

        blocks: list[str] = []
        for p in added:
            try:
                body = self.files.get_file_contents(f"{e.PathTokens.PUD}/{p}")
            except Exception as ex:
                body = f"[could not read file: {ex}]"
            blocks.append(e.Delims.FULL_FILE_BLOCK.format(p, body))

        return "\n\n".join(blocks)

    def _resolve_document_edit(self, name: str, section: str | None, domain: e.Domain | None, prompt: e.Prompt | None):
        if domain is None or prompt is None:
            return f"Document edit '{name}': no domain/prompt context", None
        matches: list[e.File] = []
        for res in self._collect_resolvers(domain, prompt):
            if isinstance(res, e.MultiDocResolver):
                for f in res.files.files:
                    if f.name == name:
                        matches.append(f)
        if not matches:
            return f"Document edit '{name}': no matching MultiDocResolver file", None

        if section is None:
            whole = [f for f in matches if f.truncation_spec is None]
            if not whole:
                return (
                    f"Document edit '{name}': no whole-document target — every '{name}' entry "
                    f"declares a truncation spec; supply section=",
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
                    f"Document edit '{name}': section '{section}' does not match any declared section "
                    f"for '{name}' (declared: {', '.join(declared)})",
                    None,
                )
            return (
                f"Document edit '{name}': section '{section}' supplied but '{name}' declares no truncation spec",
                None,
            )
        if len(sectioned) > 1:
            return (
                f"Document edit '{name}': ambiguous target ({len(sectioned)} matches for section '{section}')",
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