import hashlib
import subprocess
from importlib import import_module

from backend.stdlib import dataclass, StrEnum, Any, Path
from backend.core import entities as e
from backend.core import engine_deps as d
from backend.executor.git_ops import GitCliReader
from backend.render_pipeline.content_shaper import PromptContentShaper, SectionGeometryError

TEST_TIMEOUT_SECONDS = 10

# Module-level so every dispatch site reaches the parser through one name. The
# local assignments inside handle_path_tcs and execute re-bind it to the same
# module; a method cannot see another method's local.
mod = import_module("backend.asset_ingestion.assistant_message_parser")

# Lock-collision markers in git's own diagnostics. Reads are not retried: a retry
# loop would need the write side's lock discipline, and RepoBusyError lives in the
# repository-root git_cmds.py against an unrelated GitOpsError, so it cannot be
# imported here. What the executor does instead is name the condition to the model
# so it can re-issue deliberately. GitCliReader sets GIT_OPTIONAL_LOCKS=0, which
# keeps `git status` from taking index.lock in the first place; these markers are
# for the reads that still can collide, and for writes from a concurrent request.
_BUSY_MARKERS = (
    "index.lock",
    "another git process",
    "cannot lock ref",
    "could not lock ref",
)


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

    def _get_config(self, config: StrEnum, repo_name: str) -> e.Config | d.Missing | d.Malformed:
        # Only ever handed a project-relative PudAssets path, so this is plain
        # concatenation with no tokenization check.
        val = f"{e.PathTokens.PROJECTS}/{repo_name}/{config.value}"
        try:
            raw_content = self.files.get_file_contents(val)
            return e.Config(config.name, val, self.cfg_ingestor.get_as_dict(raw_content))
        except d.NoSuchFile: return d.Missing(config.name, val)
        except d.ConfigParseError as ex: return d.Malformed(config.name, val, str(ex))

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
    def _prefix_path(path: str, repo_name: str) -> str:
        # Model-authored node paths are project-relative; a tokenized path here has
        # already been rejected by the catalogue check upstream.
        return f"{e.PathTokens.PROJECTS}/{repo_name}/{path}"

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

    # ── read-side git dispatch ─────────────────────────────────────────

    def _dispatch_git_read(self, node: Any, repo_name: str) -> None:
        """Run one read-side git tag against the selected repository.

        Failures land on the node rather than in CallResult.errors. The round was
        structurally sound; what failed was the read, and the all-or-nothing
        invariant would otherwise discard every other call in the round for one
        unreadable ref.

        Ref validation is deliberately absent here. The guard lives in git_ops.py
        and nowhere else: pre-sanitising in the executor would give two places to
        keep the pattern in step, and the second one would drift.
        """
        node.executed = True

        if not repo_name:
            node.error = "no repository is selected, so there is no project root to read git state from"
            return

        try:
            root = self.files.get_project_root(repo_name)
        except Exception as ex:
            node.error = f"the project root for '{repo_name}' could not be resolved: {ex}"
            return

        root_path = Path(root)
        # The executor owns this validation. The reader is responsible for reading
        # git state, not for deciding the path it was handed is legitimate.
        if not root_path.is_dir():
            node.error = f"the project root '{root}' is not a directory, so git cannot be read there"
            return

        reader = GitCliReader(root_path)

        try:
            match node:
                case mod.GitStatus():
                    node.git_result = reader.status()
                case mod.GitBranches():
                    prefix = node.prefix.strip()
                    node.git_result = reader.list_branches(prefix=prefix if prefix else None)
                case mod.GitDiff():
                    patch_flag = node.patch.strip()
                    if patch_flag not in ("true", "false", ""):
                        node.error = (
                            f"patch must be 'true' or 'false', got '{patch_flag}'"
                        )
                        return
                    node.git_result = reader.diff(
                        node.base.strip(),
                        node.target.strip(),
                        include_patch=(patch_flag == "true"),
                    )
                case mod.GitCanMerge():
                    node.git_result = reader.can_merge(node.child.strip(), node.parent.strip())
                case mod.GitCanRebase():
                    node.git_result = reader.can_rebase(node.child.strip(), node.parent.strip())
                case _:
                    node.error = f"{type(node).__name__} is not a dispatched read"
                    return
        except d.GitOpsError as ex:
            node.busy = any(marker in str(ex).lower() for marker in _BUSY_MARKERS)
            node.error = str(ex)
            node.hint = ex.hint
        except Exception as ex:
            # Not a git diagnostic and not an anticipated failure. Reported as a
            # node failure rather than raised: one unreadable repository must not
            # take down a request the rest of which was valid.
            node.error = f"the read could not be completed: {ex}"

    def handle_path_tcs(self, path_tcs: list[Any], catalogue: set[str], ledger: dict[str, str], valids: list[Any], no_ops: list[Any], errs: list[Any], repo_name: str) -> None:
        seen_shows: set[str] = set()

        for node in path_tcs:
            path = node.path.strip()

            # Guarded before any path construction: _prefix_path would build
            # "<PROJECTS>/None" and Create's success condition is absence, so the write
            # would materialise a directory literally named None beneath the projects
            # root, which then enumerates as a selectable project.
            if isinstance(node, mod.Create) and not repo_name:
                errs.append("create: no repository is selected, so there is no project root to create in")
                continue

            if not isinstance(node, mod.Create) and path not in catalogue:
                errs.append(mod.PathNotInMetaError(node)) #@consultant, this should be a toolpatherror class, not pathnotinmetaerror. 
                continue

            tokenized = self._prefix_path(path, repo_name)
            fp = self._get_fingerprint(tokenized)

            match node:
                case mod.Create():
                    if fp is not None:
                        errs.append(mod.WrongToolCallError(node))
                    else:
                        valids.append(node)
                case mod.Update():
                    if fp is None:
                        errs.append(mod.WrongToolCallError(node))
                    else:
                        valids.append(node)
                case mod.Delete():
                    if fp is None:
                        errs.append(mod.WrongToolCallError(node))
                    else:
                        valids.append(node)
                case mod.Show():
                    if fp is None:
                        errs.append(mod.WrongToolCallError(node))
                    elif ledger.get(path) == fp:
                        no_ops.append(node)
                    elif path in seen_shows:
                        no_ops.append(node)
                    else:
                        seen_shows.add(path)
                        valids.append(node)

    def execute(self, repo_name: str, domain: e.Domain | None, prompt: e.Prompt | None, tree: Any, error_count: int) -> tuple[d.CallResult, int]:
        path_tcs = [*tree.get(mod.Create), *tree.get(mod.Show), *tree.get(mod.Update), *tree.get(mod.Delete)]
        doc_edits = tree.get(mod.DocEdit)
        section_edits = tree.get(mod.SectionEdit)
        run_tests = tree.get(mod.RunTests)
        # One lookup: every read-side tag subclasses GitReadNode.
        git_reads = tree.get(mod.GitReadNode)

        valids: list[Any] = []
        no_ops: list[Any] = []
        errs: list[Any] = []

        for err in tree.errs:
            errs.append(err)

        catalogue = self._meta_catalogue(domain, prompt)
        ledger = prompt.read_ledger if prompt is not None else {}
        
        self.handle_path_tcs(path_tcs, catalogue, ledger, valids, no_ops, errs, repo_name)

        valids.extend(run_tests)
        # Read-side tags carry no project path, so there is no catalogue to check
        # them against and nothing to reject before execution.
        valids.extend(git_reads)

        document_edit_errors: list[str] = []
        errored_nodes: set[int] = set()
        raws: dict[str, str] = {}
        groups: dict[str, list[tuple[Any, str, str, tuple[int, int]]]] = {}

        doc_edit_params = [(n, "doc_edit", None) for n in doc_edits] + [(n, "section_edit", n.section_header.strip()) for n in section_edits]
        
        for node, tool_name, section in doc_edit_params:
            name = node.doc_name.strip()
            err, file_obj = self._resolve_document_edit(tool_name, name, section, domain, prompt)
            if err is not None:
                document_edit_errors.append(err)
                errored_nodes.add(id(node))
                continue
            target_path = file_obj.path
            try:
                raw = self.files.get_file_contents(target_path)
            except Exception as ex:
                document_edit_errors.append(f"cannot read file: {ex}")
                errored_nodes.add(id(node))
                continue
            raws[target_path] = raw

            if file_obj.truncation_spec is None:
                region = (0, len(raw))
            else:
                try:
                    region = self.shaper.section_offsets(raw, file_obj.truncation_spec)
                except SectionGeometryError as ex:
                    document_edit_errors.append(str(ex))
                    errored_nodes.add(id(node))
                    continue

            groups.setdefault(target_path, []).append((node, name, tool_name, region))

        for path, edits in groups.items():
            for i in range(len(edits)):
                for j in range(i + 1, len(edits)):
                    node_a, name_a, tool_a, region_a = edits[i]
                    node_b, name_b, tool_b, region_b = edits[j]
                    if self._regions_intersect(region_a, region_b):
                        document_edit_errors.append(
                            f"overlaps with {tool_a} '{name_a}' on '{path}': edits to one document must not touch the same region"
                        )
                        errored_nodes.add(id(node_b))
                        
        errs.extend(document_edit_errors)

        for node in doc_edits:
            if id(node) not in errored_nodes:
                valids.append(node)
        for node in section_edits:
            if id(node) not in errored_nodes:
                valids.append(node)

        if errs:
            return d.CallResult(
                errors=errs,
                valids=[],
                no_ops=[],
            ), error_count + 1

        has_nodes = bool(path_tcs or doc_edits or section_edits or run_tests or git_reads)
        has_valids = bool(valids)

        if has_nodes and not has_valids:
            return d.CallResult(
                errors=[],
                valids=[],
                no_ops=no_ops
            ), error_count + 1

        cfg_res = self._get_config(e.PudAssets.Configs.configuration_file, repo_name)
        test_cmd = ""
        if isinstance(cfg_res, e.Config):
            test_cmd = cfg_res.data.get("system", {}).get("test_command", "")
            
        for node in run_tests:
            node.test_cmd = test_cmd

        for node in valids:
            match node:
                case mod.Create():
                    path = node.path.strip()
                    content = node.to_persist()
                    tokenized = self._prefix_path(path, repo_name)
                    try:
                        self.files.write_file(tokenized, content)
                    except Exception as ex:
                        raise RuntimeError(f"Write failed for {path}: {ex}") from ex
                case mod.Update():
                    path = node.path.strip()
                    content = node.to_persist()
                    tokenized = self._prefix_path(path, repo_name)
                    try:
                        self.files.write_file(tokenized, content)
                    except Exception as ex:
                        raise RuntimeError(f"Update failed for {path}: {ex}") from ex
                case mod.Delete():
                    path = node.path.strip()
                    content = node.to_persist()
                    tokenized = self._prefix_path(path, repo_name)
                    try:
                        self.files.delete_file(tokenized)
                    except Exception as ex:
                        raise RuntimeError(f"Delete failed for {path}: {ex}") from ex
                case mod.Show():
                    path = node.path.strip()
                    tokenized = self._prefix_path(path, repo_name)
                    fp = self._get_fingerprint(tokenized)
                    if prompt is not None:
                        prompt.read_ledger[path] = fp
                case mod.RunTests():
                    if not node.test_cmd:
                        node.executed = True
                        node.test_output = "No test command configured."
                        continue

                    if not repo_name:
                        node.executed = True
                        node.test_output = "No repository was selected, so there is no project root to run tests in."
                        continue
                    
                    try:
                        process = subprocess.run(
                            node.test_cmd,
                            shell=True,
                            capture_output=True,
                            text=True,
                            cwd=self.files.get_project_root(repo_name),
                            timeout=TEST_TIMEOUT_SECONDS
                        )
                        output = process.stdout
                        if process.stderr:
                            output += ("\n" if output else "") + process.stderr
                        node.test_output = output
                    except subprocess.TimeoutExpired:
                        # POSIX subprocess.run discards captured output on timeout, so there
                        # is no partial output to report. Placed before the generic handler
                        # because TimeoutExpired subclasses SubprocessError, and therefore
                        # Exception.
                        node.test_output = f"Test command timed out after {TEST_TIMEOUT_SECONDS} seconds."
                    except Exception as ex:
                        node.test_output = f"Failed to run tests: {ex}"
                    
                    node.executed = True
                case mod.GitReadNode():
                    self._dispatch_git_read(node, repo_name)

        groups_exec: dict[str, list[tuple[Any, str, str, tuple[int, int]]]] = {}
        for node, tool_name, section in doc_edit_params:
            if id(node) in errored_nodes:
                continue
                
            name = node.doc_name.strip()
            err, file_obj = self._resolve_document_edit(tool_name, name, section, domain, prompt)
            target_path = file_obj.path
            raw = raws[target_path]
            
            if file_obj.truncation_spec is None:
                region = (0, len(raw))
            else:
                region = self.shaper.section_offsets(raw, file_obj.truncation_spec)
            
            groups_exec.setdefault(target_path, []).append((node, name, tool_name, region))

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