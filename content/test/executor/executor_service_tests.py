import unittest

from importlib import import_module

from backend.core import entities as e
from backend.core import engine_deps as d
from backend.executor.executor_service import ExecutorServiceImpl
from backend.tooling import file_resolution as fr

from stubs import StubDiskPort, _envelope

_parser = import_module("backend.asset_ingestion.assistant_message_parser")
ParseResult = _parser.ParseResult
Create = _parser.Create
Update = _parser.Update
Delete = _parser.Delete
Show = _parser.Show
DocEdit = _parser.DocEdit
SectionEdit = _parser.SectionEdit
ToolCalls = _parser.ToolCalls

REPO_NAME = "repo"
BACKLOG_PATH = e.PudAssets.Documentation.BACKLOG
RESOLVED_BACKLOG_PATH = f"{e.PathTokens.PROJECTS}/{REPO_NAME}/{BACKLOG_PATH}"
BACKLOG_NAME = BACKLOG_PATH.rsplit("/", 1)[-1]


# ── stubs ──────────────────────────────────────────────────────────────


class StubConfigParserPort(d.ConfigParserPort):
    def get_as_dict(self, raw_text: str) -> dict:
        return {"system": {"test_command": ""}}


# ── helpers ────────────────────────────────────────────────────────────


def _service(contents: dict[str, str] | None = None) -> tuple[StubDiskPort, ExecutorServiceImpl]:
    files = StubDiskPort(contents)
    return files, ExecutorServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())


def _unclosed(node) -> str:
    """Fragment a node contributes when its closing tag never arrives."""
    closer = type(node).build_pattern("CLOSE", node.tag_attrs)
    return node.reassemble().removesuffix(closer)


def _make_file(path: str, spec: e.TruncationSpec | None = None) -> e.File:
    name = path.rsplit("/", 1)[-1]
    resolved = path if path.startswith(f"{e.PathTokens.PROJECTS}/") else f"{e.PathTokens.PROJECTS}/{REPO_NAME}/{path}"
    return e.File(name=name, truncation_spec=spec, path=resolved)


def _entities_no_docs() -> tuple[e.Domain | None, e.Prompt | None]:
    """No domain, no prompt — used for mutation tests that don't need context."""
    return None, None


def _entities_with_docs(files: list[e.File]) -> tuple[e.Domain, e.Prompt]:
    """Domain and prompt carrying a MultiDocResolver with the given files."""
    resolver = e.MultiDocResolver(
        anchor="docs",
        files=e.Filelist(name=None, files=files),
    )
    prompt = e.Prompt(
        name="p",
        render=e.Render(resolvers=[resolver], inherit_domain=False),
        expanded_paths=[],
    )
    domain = e.Domain(name="d", prompts=[], resolvers=[])
    return domain, prompt


def _entities_with_meta_files(meta_files: list[str]) -> tuple[e.Domain | None, e.Prompt | None]:
    """Prompt carrying a RepoContentResolver whose catalogue includes meta_files."""
    resolver = e.RepoContentResolver(
        anchor="repo",
        content_fileset=None,
        meta_fileset=None,
        meta_files=meta_files,
    )
    prompt = e.Prompt(
        name="p",
        render=e.Render(resolvers=[resolver], inherit_domain=False),
        expanded_paths=[],
    )
    return None, prompt


def _resolver_sentence(service, tool: str, path: str, domain, prompt) -> str:
    """The sentence the shared resolver produces for this exact call."""
    return fr.resolve_file_write(
        tool, REPO_NAME, path, domain, prompt, service._path_exists
    )[0].message


# ── pre-flight rejection tests ─────────────────────────────────────────


class TestExecutorPreFlight(unittest.TestCase):

    def _assert_all_or_nothing(self, result: d.CallResult) -> None:
        has_errors = len(result.errors) > 0
        happy_lists = [result.valids, result.no_ops]

        if has_errors:
            for l in happy_lists:
                self.assertEqual(l, [], "Happy-path list should be empty when errors are present")
        else:
            self.assertEqual(len(result.errors), 0, "Error list should be empty when no errors")

    def test_reject_parse_error(self):
        path = "src/foo.py"
        raw = _envelope(_unclosed(Create(["```python\nx = 1\n```"], path=path)))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_no_docs()

        _, service = _service()
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self._assert_all_or_nothing(result)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("create", str(result.errors[0]))
        self.assertIn(path, str(result.errors[0]))

    def test_reject_create_on_existing_path(self):
        tokenized = "<PROJECTS>/repo/src/calculator.py"
        _, service = _service({tokenized: "existing-content"})

        raw = _envelope(Create(["```python\ndef new(): pass\n```"], path="src/calculator.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/calculator.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self._assert_all_or_nothing(result)
        self.assertIsInstance(result.errors[0], _parser.WrongToolCallError)
        self.assertEqual(result.valids, [])
        # The message is the resolver's own sentence, so the two routes say the same
        # thing about the same guard.
        self.assertEqual(
            str(result.errors[0]),
            _resolver_sentence(service, fr.CREATE, "src/calculator.py", domain, prompt),
        )
        self.assertIn("already exists", str(result.errors[0]))
        self.assertIn("update", str(result.errors[0]))

    def test_failed_preflight_reports_no_expansions(self):
        tokenized = "<PROJECTS>/repo/src/calculator.py"
        _, service = _service({tokenized: "existing-content"})

        raw = _envelope(
            Show(path="src/calculator.py"),
            Create(["```python\ndef new(): pass\n```"], path="src/calculator.py"),
        )
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/calculator.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self.assertEqual(
            result.valids,
            [],
            "A rejected round must not report shows the model never received",
        )
        self.assertEqual(result.no_ops, [])

    def test_reject_update_on_missing_path(self):
        _, service = _service()

        raw = _envelope(Update(["```python\ndef ghost(): pass\n```"], path="src/ghost.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/ghost.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self._assert_all_or_nothing(result)
        self.assertIsInstance(result.errors[0], _parser.WrongToolCallError)
        self.assertEqual(
            str(result.errors[0]),
            _resolver_sentence(service, fr.UPDATE, "src/ghost.py", domain, prompt),
        )
        self.assertIn("no such file", str(result.errors[0]))
        self.assertIn("create", str(result.errors[0]))

    def test_reject_delete_on_missing_path(self):
        _, service = _service()

        raw = _envelope(Delete(path="src/phantom.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/phantom.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self._assert_all_or_nothing(result)
        self.assertIsInstance(result.errors[0], _parser.WrongToolCallError)
        self.assertEqual(
            str(result.errors[0]),
            _resolver_sentence(service, fr.DELETE, "src/phantom.py", domain, prompt),
        )
        self.assertIn("no such file", str(result.errors[0]))

    def test_reject_a_write_outside_the_catalogue(self):
        _, service = _service({"<PROJECTS>/repo/src/ghost.py": "x"})

        raw = _envelope(Update(["y"], path="src/ghost.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/other.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self.assertIsInstance(result.errors[0], _parser.PathNotInMetaError)
        self.assertEqual(
            str(result.errors[0]),
            _resolver_sentence(service, fr.UPDATE, "src/ghost.py", domain, prompt),
        )

    def test_an_escaping_path_is_refused_before_any_disk_work(self):
        files, service = _service({"<PROJECTS>/repo/src/ghost.py": "x"})

        raw = _envelope(Delete(path="../outside.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["../outside.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self.assertEqual(result.valids, [])
        self.assertEqual(files._writes, [])
        self.assertIn("..", str(result.errors[0]))

    def test_an_absolute_path_is_refused_on_every_write(self):
        _, service = _service()
        domain, prompt = _entities_with_meta_files(["src/ghost.py"])

        for node in (
            Create(["x = 1"], path="/etc/passwd"),
            Update(["x = 1"], path="/etc/passwd"),
            Delete(path="/etc/passwd"),
        ):
            with self.subTest(tool=type(node).__name__):
                raw = _envelope(node)
                tree = ParseResult.from_text(raw)
                result, err_count = service.execute("repo", domain, prompt, tree, 0)

                self.assertEqual(err_count, 1)
                self.assertIn("project-relative", str(result.errors[0]))

    def test_error_count_increments_on_validation_errors(self):
        _, service = _service()
        raw = _envelope(Create(["x = 1"], path="src/foo.py"), Update(["y = 2"], path="src/missing.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/foo.py", "src/missing.py"])

        result, err_count = service.execute("repo", domain, prompt, tree, 0)
        self.assertEqual(err_count, 1)
        self.assertTrue(len(result.errors) > 0)

        result, err_count = service.execute("repo", domain, prompt, tree, 1)
        self.assertEqual(err_count, 2)

    def test_error_count_resets_on_success(self):
        _, service = _service({"<PROJECTS>/repo/src/foo.py": "old"})
        raw = _envelope(Update(["new"], path="src/foo.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/foo.py"])

        result, err_count = service.execute("repo", domain, prompt, tree, 2)
        self.assertEqual(err_count, 2)
        self.assertEqual(len(result.errors), 0)


# ── disk mutation tests ───────────────────────────────────────────────


class TestExecutorMutations(unittest.TestCase):

    def test_create_surfaces(self):
        _, service = _service()

        raw = _envelope("Some prose ", Create(["x = 1"], path="src/foo.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/foo.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 1)
        self.assertIsInstance(result.valids[0], Create)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.no_ops, [])

    def test_update_surfaces(self):
        _, service = _service({"<PROJECTS>/repo/src/foo.py": "old"})

        raw = _envelope(Update(["new"], path="src/foo.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/foo.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 1)
        self.assertIsInstance(result.valids[0], Update)

    def test_delete_surfaces(self):
        _, service = _service({"<PROJECTS>/repo/src/foo.py": "existing"})

        raw = _envelope("Some prose ", Delete(path="src/foo.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/foo.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 1)
        self.assertIsInstance(result.valids[0], Delete)
        self.assertEqual(result.errors, [])

    def test_the_tokenized_path_the_resolver_returned_is_what_is_written(self):
        files, service = _service({"<PROJECTS>/repo/src/foo.py": "old"})

        raw = _envelope(Update(["new"], path="src/foo.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/foo.py"])
        service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(files._writes, [("<PROJECTS>/repo/src/foo.py", "new")])

    def test_delete_is_pruned_through_the_adapter(self):
        files, service = _service({"<PROJECTS>/repo/src/foo.py": "existing"})

        raw = _envelope(Delete(path="src/foo.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/foo.py"])
        service.execute("repo", domain, prompt, tree, 0)

        self.assertNotIn("<PROJECTS>/repo/src/foo.py", files._contents)

    def test_multiple_mixed_mutations(self):
        _, service = _service({"<PROJECTS>/repo/src/existing.py": "old"})

        raw = _envelope(
            Create(["new = 1"], path="src/brand_new.py"),
            Update(["updated = 2"], path="src/existing.py"),
            Delete(path="src/to_remove.py"),
        )
        service.files._contents["<PROJECTS>/repo/src/to_remove.py"] = "bye"
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files([
            "src/brand_new.py", "src/existing.py", "src/to_remove.py"
        ])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 3)


# ── show expansion ledger tests ───────────────────────────────────────


class TestExecutorShowExpansion(unittest.TestCase):

    def test_show_in_catalogue_added_to_valids(self):
        _, service = _service({"<PROJECTS>/repo/src/foo.py": "some content"})

        raw = _envelope("Some prose ", Show(path="src/foo.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/foo.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 1)
        self.assertIsInstance(result.valids[0], Show)
        self.assertIn("src/foo.py", prompt.read_ledger)

    def test_show_not_in_catalogue_errors(self):
        _, service = _service({"<PROJECTS>/repo/src/foo.py": "content"})

        raw = _envelope(Show(path="src/unknown.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/foo.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self.assertEqual(len(result.errors), 1)
        self.assertIsInstance(result.errors[0], _parser.PathNotInMetaError)
        self.assertEqual(len(result.valids), 0)

    def test_duplicate_show_only_added_once(self):
        _, service = _service({"<PROJECTS>/repo/a.py": "aaa"})

        raw = _envelope(Show(path="a.py"), Show(path="a.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["a.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 1)
        self.assertEqual(len(result.no_ops), 1)
        self.assertIsInstance(result.valids[0], Show)
        self.assertIsInstance(result.no_ops[0], Show)

    def test_show_in_ledger_is_no_op(self):
        _, service = _service({"<PROJECTS>/repo/a.py": "aaa"})
        domain, prompt = _entities_with_meta_files(["a.py"])
        prompt.read_ledger["a.py"] = service._get_fingerprint("<PROJECTS>/repo/a.py")

        raw = _envelope(Show(path="a.py"))
        tree = ParseResult.from_text(raw)

        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self.assertEqual(len(result.valids), 0)
        self.assertEqual(len(result.no_ops), 1)

    def test_multiple_shows_all_added(self):
        _, service = _service({"<PROJECTS>/repo/a.py": "aaa", "<PROJECTS>/repo/b.py": "bbb"})
        raw = _envelope(Show(path="a.py"), Show(path="b.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["a.py", "b.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 2)


# ── the tag route's grounding, asserted so it cannot move quietly ──────


class TestTagRouteGrounding(unittest.TestCase):
    """The channel route moved to the agent fileset while ``handle_path_tcs``
    kept the render catalogue. These assert the half that stayed, at the level
    of the shared resolver, so a later edit to it cannot quietly move.
    """

    def test_create_never_consults_the_catalogue(self):
        _, service = _service()
        domain, prompt = _entities_with_meta_files(["src/other.py"])

        refusal, tokenized = fr.resolve_file_write(
            fr.CREATE, REPO_NAME, "src/brand_new.py", domain, prompt,
            service._path_exists,
        )

        self.assertIsNone(refusal)
        self.assertEqual(
            tokenized, f"{e.PathTokens.PROJECTS}/{REPO_NAME}/src/brand_new.py"
        )

    def test_create_refuses_an_existing_file_rather_than_the_catalogue(self):
        _, service = _service({"<PROJECTS>/repo/src/foo.py": "old"})
        domain, prompt = _entities_with_meta_files(["src/other.py"])

        refusal, tokenized = fr.resolve_file_write(
            fr.CREATE, REPO_NAME, "src/foo.py", domain, prompt,
            service._path_exists,
        )

        self.assertIsNotNone(refusal)
        self.assertIsNone(tokenized)
        self.assertEqual(refusal.code, fr.WRONG_TOOL)

    def test_update_still_refuses_a_path_outside_the_catalogue(self):
        _, service = _service({"<PROJECTS>/repo/src/foo.py": "old"})
        domain, prompt = _entities_with_meta_files(["src/other.py"])

        refusal, tokenized = fr.resolve_file_write(
            fr.UPDATE, REPO_NAME, "src/foo.py", domain, prompt,
            service._path_exists,
        )

        self.assertIsNotNone(refusal)
        self.assertIsNone(tokenized)
        self.assertEqual(refusal.code, fr.NOT_IN_CATALOGUE)

    def test_delete_still_refuses_a_path_outside_the_catalogue(self):
        _, service = _service({"<PROJECTS>/repo/src/foo.py": "old"})
        domain, prompt = _entities_with_meta_files(["src/other.py"])

        refusal, tokenized = fr.resolve_file_write(
            fr.DELETE, REPO_NAME, "src/foo.py", domain, prompt,
            service._path_exists,
        )

        self.assertIsNotNone(refusal)
        self.assertEqual(refusal.code, fr.NOT_IN_CATALOGUE)

    def test_the_tag_route_still_maps_a_catalogue_refusal_onto_path_not_in_meta(self):
        _, service = _service({"<PROJECTS>/repo/src/foo.py": "old"})

        raw = _envelope(Update(["y"], path="src/foo.py"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_meta_files(["src/other.py"])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self.assertIsInstance(result.errors[0], _parser.PathNotInMetaError)

    def test_the_tag_route_still_refuses_with_no_render_context(self):
        _, service = _service()

        refusal, tokenized = fr.resolve_file_write(
            fr.UPDATE, REPO_NAME, "src/foo.py", None, None,
            service._path_exists,
        )

        self.assertIsNotNone(refusal)
        self.assertEqual(refusal.code, fr.NO_CONTEXT)


# ── document edit splicing tests ──────────────────────────────────────


class TestExecutorDocumentEdit(unittest.TestCase):

    def test_happy_path_section_edit(self):
        files, service = _service({RESOLVED_BACKLOG_PATH: "line1\nmarker\nold\nmarker\nend"})
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^marker", up_to=r"^marker", section="excerpt")

        raw = _envelope(SectionEdit(["new content"], doc_name=BACKLOG_NAME, section_header="excerpt"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_docs([_make_file(BACKLOG_PATH, spec)])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 1)
        self.assertIsInstance(result.valids[0], SectionEdit)
        self.assertEqual(result.errors, [])
        self.assertEqual(files._contents[RESOLVED_BACKLOG_PATH], "line1\nmarker\nnew content\nmarker\nend")

    def test_discarded_tail_lines_preserved_in_head(self):
        files, service = _service({RESOLVED_BACKLOG_PATH: "a\nb\nc\nd"})
        spec = e.TruncationSpec(tail_lines=2, from_line=None, up_to=None, section="tail")

        raw = _envelope(SectionEdit(["new content"], doc_name=BACKLOG_NAME, section_header="tail"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_docs([_make_file(BACKLOG_PATH, spec)])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 1)
        self.assertIsInstance(result.valids[0], SectionEdit)
        self.assertEqual(files._contents[RESOLVED_BACKLOG_PATH], "a\nb\nnew content\n")

    def test_empty_newcontent_allowed(self):
        files, service = _service({RESOLVED_BACKLOG_PATH: "line1\nmarker\nold\nmarker\nend"})
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^marker", up_to=r"^marker", section="excerpt")

        raw = _envelope(SectionEdit([], doc_name=BACKLOG_NAME, section_header="excerpt"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_docs([_make_file(BACKLOG_PATH, spec)])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 1)
        self.assertIsInstance(result.valids[0], SectionEdit)
        self.assertEqual(files._contents[RESOLVED_BACKLOG_PATH], "line1\nmarker\nmarker\nend")

    def test_no_truncation_spec_replaces_whole_file(self):
        files, service = _service({RESOLVED_BACKLOG_PATH: "line1\nline2\nline3"})

        raw = _envelope(DocEdit(["new content"], doc_name=BACKLOG_NAME))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_docs([_make_file(BACKLOG_PATH)])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 1)
        self.assertIsInstance(result.valids[0], DocEdit)
        self.assertEqual(result.errors, [])
        self.assertEqual(files._contents[RESOLVED_BACKLOG_PATH], "new content\n")

    def test_name_only_edit_reports_whole_document_target_error(self):
        files, service = _service({RESOLVED_BACKLOG_PATH: "content"})
        spec = e.TruncationSpec(tail_lines=None, from_line=None, up_to=None, section="excerpt")

        raw = _envelope(DocEdit(["new content"], doc_name=BACKLOG_NAME))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_docs([_make_file(BACKLOG_PATH, spec)])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self.assertEqual(len(result.valids), 0)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("no whole-document target", result.errors[0])
        self.assertIn("declares a truncation spec", result.errors[0])

    def test_ambiguous_section_target_errors(self):
        files, service = _service({RESOLVED_BACKLOG_PATH: "content"})
        spec_a = e.TruncationSpec(tail_lines=None, from_line=r"^a", up_to=r"^b", section="dup")
        spec_b = e.TruncationSpec(tail_lines=None, from_line=r"^c", up_to=r"^d", section="dup")

        raw = _envelope(SectionEdit(["new content"], doc_name=BACKLOG_NAME, section_header="dup"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_docs([
            _make_file(BACKLOG_PATH, spec_a),
            _make_file(BACKLOG_PATH, spec_b),
        ])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self.assertEqual(len(result.valids), 0)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("ambiguous", result.errors[0])

    def test_section_not_declared_errors(self):
        files, service = _service({RESOLVED_BACKLOG_PATH: "content"})
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^a", up_to=r"^b", section="history tail")

        raw = _envelope(SectionEdit(["new content"], doc_name=BACKLOG_NAME, section_header="other"))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_docs([_make_file(BACKLOG_PATH, spec)])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self.assertEqual(len(result.valids), 0)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("section", result.errors[0])

    def test_two_disjoint_section_edits_to_one_file_apply(self):
        content = "A\nm1\nx\nm1\nB\nm2\ny\nm2\nC"
        files, service = _service({RESOLVED_BACKLOG_PATH: content})
        spec_one = e.TruncationSpec(tail_lines=None, from_line=r"^m1", up_to=r"^m1", section="one")
        spec_two = e.TruncationSpec(tail_lines=None, from_line=r"^m2", up_to=r"^m2", section="two")

        raw = _envelope(
            SectionEdit(["Y"], doc_name=BACKLOG_NAME, section_header="two"),
            SectionEdit(["X"], doc_name=BACKLOG_NAME, section_header="one"),
        )
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_docs([
            _make_file(BACKLOG_PATH, spec_one),
            _make_file(BACKLOG_PATH, spec_two),
        ])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.valids), 2)
        self.assertIsInstance(result.valids[0], SectionEdit)
        self.assertIsInstance(result.valids[1], SectionEdit)
        self.assertEqual(files._contents[RESOLVED_BACKLOG_PATH], "A\nm1\nX\nm1\nB\nm2\nY\nm2\nC")

    def test_same_section_twice_rejected_as_overlap(self):
        files, service = _service({RESOLVED_BACKLOG_PATH: "A\nm\nx\nm\nC"})
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^m", up_to=r"^m", section="excerpt")

        raw = _envelope(
            SectionEdit(["first"], doc_name=BACKLOG_NAME, section_header="excerpt"),
            SectionEdit(["second"], doc_name=BACKLOG_NAME, section_header="excerpt"),
        )
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_with_docs([_make_file(BACKLOG_PATH, spec)])
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self.assertEqual(len(result.valids), 0)
        self.assertTrue(len(result.errors) >= 1)
        self.assertIn("overlap", "\n".join([str(err) for err in result.errors]))
        self.assertEqual(files._writes, [])

    def test_no_domain_prompt_errors(self):
        files, service = _service({RESOLVED_BACKLOG_PATH: "content"})

        raw = _envelope(DocEdit(["new content"], doc_name=BACKLOG_NAME))
        tree = ParseResult.from_text(raw)
        domain, prompt = _entities_no_docs()
        result, err_count = service.execute("repo", domain, prompt, tree, 0)

        self.assertEqual(err_count, 1)
        self.assertEqual(len(result.valids), 0)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("no domain/prompt context", result.errors[0])


if __name__ == "__main__":
    unittest.main()