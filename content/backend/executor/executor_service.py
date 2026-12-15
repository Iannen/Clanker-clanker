import hashlib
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

    def _get_fingerprint(self, path: str) -> str | None:
        try:
            content = self.files.get_file_contents(path)
            return hashlib.sha256(content.encode('utf-8')).hexdigest()
        except Exception:
            return None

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

    def execute(self, domain: e.Domain | None, prompt: e.Prompt | None, tree: Any, error_count: int) -> tuple[d.CallResult, int]:
        mod = import_module("backend.asset_ingestion.assistant_message_parser")
        
        all_nodes = []
        def collect(node):
            if isinstance(node, mod.ToolCalls):
                for child in node.children:
                    collect(child)
            elif isinstance(node, (mod.Show, mod.Create, mod.Update, mod.Delete, mod.DocEdit, mod.SectionEdit, mod.RunTests)):
                all_nodes.append(node)
        for child in tree.children:
            collect(child)

        valids: list[Any] = []
        no_ops: list[Any] = []
        errs: list[tuple[Any, str]] = []

        for err in tree.errs:
            errs.append((None, str(err)))

        catalogue = self._meta_catalogue(domain, prompt)
        ledger = prompt.read_ledger if prompt is not None else {}
        
        seen_shows: set[str] = set()

        for node in all_nodes:
            if isinstance(node, mod.Show):
                path = node.path.strip()
                if path not in catalogue:
                    errs.append((node, "path not in permitted meta set"))
                    continue
                
                tokenized = self._prefix_path(path)
                fp = self._get_fingerprint(tokenized)
                if fp is None:
                    errs.append((node, "missing on disk"))
                    continue
                    
                if ledger.get(path) == fp:
                    no_ops.append(node)
                    continue
                    
                if path in seen_shows:
                    no_ops.append(node)
                    continue
                    
                seen_shows.add(path)
                valids.append(node)
            
            elif isinstance(node, mod.Create):
                path = node.path.strip()
                tokenized = self._prefix_path(path)
                if self._get_fingerprint(tokenized) is not None:
                    errs.append((node, "path already exists (create target)"))
                else:
                    valids.append(node)
                    
            elif isinstance(node, mod.Update):
                path = node.path.strip()
                tokenized = self._prefix_path(path)
                if self._get_fingerprint(tokenized) is None:
                    errs.append((node, "path does not exist"))
                else:
                    valids.append(node)
                    
            elif isinstance(node, mod.Delete):
                path = node.path.strip()
                tokenized = self._prefix_path(path)
                if self._get_fingerprint(tokenized) is None:
                    errs.append((node, "path does not exist"))
                else:
                    valids.append(node)
                    
            elif isinstance(node, mod.RunTests):
                valids.append(node)

        doc_edit_nodes = [n for n in all_nodes if isinstance(n, (mod.DocEdit, mod.SectionEdit))]
        document_edit_errors: list[tuple[Any, str]] = []
        raws: dict[str, str] = {}
        groups: dict[str, list[tuple[Any, str, str, tuple[int, int]]]] = {}

        for node in doc_edit_nodes:
            tool_name = "doc_edit" if isinstance(node, mod.DocEdit) else "section_edit"
            name = node.doc_name.strip()
            section = node.section_header.strip() if isinstance(node, mod.SectionEdit) else None
            
            err, file_obj = self._resolve_document_edit(tool_name, name, section, domain, prompt)
            if err is not None:
                document_edit_errors.append((node, err))
                continue
            try:
                raw = self.files.get_file_contents(file_obj.path)
            except Exception as ex:
                document_edit_errors.append((node, f"cannot read file: {ex}"))
                continue
            raws[file_obj.path] = raw

            if file_obj.truncation_spec is None:
                region = (0, len(raw))
            else:
                try:
                    region = self.shaper.section_offsets(raw, file_obj.truncation_spec)
                except SectionGeometryError as ex:
                    document_edit_errors.append((node, str(ex)))
                    continue

            groups.setdefault(file_obj.path, []).append((node, name, tool_name, region))

        for path, edits in groups.items():
            for i in range(len(edits)):
                for j in range(i + 1, len(edits)):
                    node_a, name_a, tool_a, region_a = edits[i]
                    node_b, name_b, tool_b, region_b = edits[j]
                    if self._regions_intersect(region_a, region_b):
                        document_edit_errors.append(
                            (node_b, 
                             f"overlaps with {tool_a} '{name_a}' on '{path}': edits to one document must not touch the same region")
                        )
                        
        errored_nodes = set(map(id, [e[0] for e in document_edit_errors]))
        for node in doc_edit_nodes:
            if id(node) not in errored_nodes:
                valids.append(node)
        errs.extend(document_edit_errors)

        if errs:
            return d.CallResult(
                errors=errs,
                valids=[],
                no_ops=[],
            ), error_count + 1

        if all_nodes and not valids:
            return d.CallResult(
                errors=[],
                valids=[],
                no_ops=no_ops
            ), error_count + 1

        cfg_res = self._get_config(e.PudAssets.Configs.configuration_file)
        test_cmd = ""
        if isinstance(cfg_res, e.Config):
            test_cmd = cfg_res.data.get("system", {}).get("test_command", "")
            
        run_tests = tree.get(mod.RunTests)
        for node in run_tests:
            node.test_cmd = test_cmd

        for node in valids:
            if isinstance(node, mod.Create):
                path = node.path.strip()
                content = node.to_persist()
                tokenized = self._prefix_path(path)
                try:
                    self.files.write_file(tokenized, content)
                except Exception as ex:
                    raise RuntimeError(f"Write failed for {path}: {ex}") from ex
                    
            elif isinstance(node, mod.Update):
                path = node.path.strip()
                content = node.to_persist()
                tokenized = self._prefix_path(path)
                try:
                    self.files.write_file(tokenized, content)
                except Exception as ex:
                    raise RuntimeError(f"Update failed for {path}: {ex}") from ex
                    
            elif isinstance(node, mod.Delete):
                path = node.path.strip()
                tokenized = self._prefix_path(path)
                try:
                    self.files.delete_file(tokenized)
                except Exception as ex:
                    raise RuntimeError(f"Delete failed for {path}: {ex}") from ex
                    
            elif isinstance(node, mod.Show):
                path = node.path.strip()
                tokenized = self._prefix_path(path)
                fp = self._get_fingerprint(tokenized)
                if prompt is not None:
                    prompt.read_ledger[path] = fp

            elif isinstance(node, mod.RunTests):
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

        groups_exec: dict[str, list[tuple[Any, str, str, tuple[int, int]]]] = {}
        for node in valids:
            if isinstance(node, (mod.DocEdit, mod.SectionEdit)):
                tool_name = "doc_edit" if isinstance(node, mod.DocEdit) else "section_edit"
                name = node.doc_name.strip()
                section = node.section_header.strip() if isinstance(node, mod.SectionEdit) else None
                
                err, file_obj = self._resolve_document_edit(tool_name, name, section, domain, prompt)
                raw = raws[file_obj.path]
                
                if file_obj.truncation_spec is None:
                    region = (0, len(raw))
                else:
                    region = self.shaper.section_offsets(raw, file_obj.truncation_spec)
                
                groups_exec.setdefault(file_obj.path, []).append((node, name, tool_name, region))

        for path, edits in groups_exec.items():
            temp = raws[path]
            shift = 0
            for node, name, tool_name, (start, end) in sorted(edits, key=lambda item: item[3][0]):
                content = node.to_persist()
                newcontent = content + "\n" if content else content
                start_off = start + shift
                end_off = end + shift
                temp = temp[:start_off] + newcontent + temp[end_off:]
                shift += len(newcontent) - (end - start)
            try:
                self.files.write_file(path, temp)
            except Exception as ex:
                raise RuntimeError(f"Document edit failed for {path}: {ex}") from ex

        return d.CallResult(
            errors=[],
            valids=valids,
            no_ops=no_ops,
            run_tests=run_tests
        ), error_count