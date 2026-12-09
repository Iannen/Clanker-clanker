import unittest

from importlib import import_module

from backend.core import entities as e
from backend.core import engine_deps as d
from backend.asset_ingestion import IngestionServiceImpl


_parser = import_module("backend.asset_ingestion.assistant_message_parser")
Create = _parser.Create
Update = _parser.Update
Delete = _parser.Delete
Show = _parser.Show
DocumentEdit = _parser.DocumentEdit
DocumentEditSectioned = _parser.DocumentEditSectioned
ToolCalls = _parser.ToolCalls


BACKLOG_PATH = e.PudAssets.Documentation.BACKLOG
BACKLOG_NAME = BACKLOG_PATH.rsplit("/", 1)[-1]


class StubDiskPort(d.DiskPort):
    """One double for every case: a contents dict the service reads and writes."""

    def __init__(self, contents: dict[str, str] | None = None):
        self._contents: dict[str, str] = dict(contents or {})
        self._writes: list[tuple[str, str]] = []

    def get_file_contents(self, tokenized_path: str) -> str:
        if tokenized_path in self._contents:
            return self._contents[tokenized_path]
        raise d.NoSuchFile from FileNotFoundError(f"Mock: {tokenized_path} not found")

    def create_dir(self, tokenized_path: str) -> None:
        pass

    def copy_file(self, from_path: str, to_path: str) -> None:
        pass

    def write_file(self, tokenized_path: str, content: str) -> None:
        self._writes.append((tokenized_path, content))
        self._contents[tokenized_path] = content

    def delete_file(self, tokenized_path: str) -> None:
        self._contents.pop(tokenized_path, None)

    def is_cwd_script_dir(self) -> bool:
        return False

    def get_file_paths(self, basepath_token: str, rel_roots: list[str], missing_ok: bool = False) -> set[str]:
        return set()

    def get_dir_manifest(self, basepath_token: str, rel_roots: list[str] | None = None) -> set[str]:
        return set()


class StubConfigParserPort(d.ConfigParserPort):
    def get_as_dict(self, raw_text: str) -> dict:
        return {}


def _service(contents: dict[str, str] | None = None) -> tuple[StubDiskPort, IngestionServiceImpl]:
    """The disk/service pair every case needs."""
    files = StubDiskPort(contents)
    return files, IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())


def _envelope(*children) -> str:
    """Assemble a tool_calls envelope from node children.

    num_calls is the child count and is true by construction. Plain string children
    carry prose and do not count as calls.
    """
    calls = [child for child in children if not isinstance(child, str)]
    return ToolCalls(list(children), num_calls=str(len(calls))).reassemble()


def _unclosed(node) -> str:
    """The fragment a node contributes when its closing tag never arrives.

    Derived by dropping the closer the node would itself have emitted, so a case can
    put malformed markup in front of the service without hand-writing tag spelling.
    """
    closer = type(node).build_pattern("CLOSE", node.tag_attrs)
    return node.reassemble().removesuffix(closer)


def _file_entry(path: str, spec: e.TruncationSpec | None = None) -> dict:
    """A multi-document-retrieval file entry in wire form.

    'name' is what a document_edit addresses; 'path' is where the service reads and
    writes. In production a validator resolves one from the other against the asset
    manifest, but that validator never runs in these tests, so the builder emits both
    or it hands the service entities that could not exist at boot.
    """
    return {
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "truncation_spec": None if spec is None else {
            "tail_lines": spec.tail_lines,
            "from_line": spec.from_line,
            "up_to": spec.up_to,
            "section": spec.section,
        },
    }


def _request(content: str, doc_files: list[dict] | None = None) -> dict:
    """Build a wire body. domain and prompt are present together or absent together."""
    body: dict = {"content": content}
    if doc_files is None:
        return body

    body["domain"] = {"name": "d", "prompts": [], "resolvers": []}
    body["prompt"] = {
        "name": "p",
        "expanded_paths": [],
        "render": {
            "resolvers": [{
                "type": "multi-document-retrieval",
                "anchor": "docs",
                "files": doc_files,
            }],
            "inherit_domain": False,
        },
    }
    return body


class TestIngestionServiceRejection(unittest.TestCase):

    def setUp(self):
        self.files, self.service = _service()

    def _assert_all_or_nothing(self, result: d.IngestApplyResult) -> None:
        error_lists = [result.parse_errors, result.missing_paths, result.unexpected_paths, result.document_edit_errors]
        has_errors = any(len(l) > 0 for l in error_lists)
        happy_lists = [result.created, result.updated, result.deleted, result.document_edits]

        if has_errors:
            for l in happy_lists:
                self.assertEqual(l, [], "Happy-path list should be empty when errors are present")
        else:
            for l in error_lists:
                self.assertEqual(l, [], "Error list should be empty when no errors")

    def test_reject_parse_error(self):
        path = "src/foo.py"
        raw = _envelope(_unclosed(Create(["```python\nx = 1\n```"], path=path)))
        result = self.service.process_message(_request(raw))

        self._assert_all_or_nothing(result)
        self.assertEqual(len(result.parse_errors), 1)
        self.assertIn("create", result.parse_errors[0])
        self.assertIn(path, result.parse_errors[0])
        self.assertEqual(result.created, [])
        self.assertEqual(result.updated, [])
        self.assertEqual(result.deleted, [])
        self.assertEqual(result.missing_paths, [])
        self.assertEqual(result.unexpected_paths, [])

    def test_reject_create_on_existing_path(self):
        tokenized = "<PUD>/src/calculator.py"
        self.files, self.service = _service({tokenized: "existing-content"})

        raw = _envelope(
            Create(["```python\ndef new_thing(): pass\n```"], path="src/calculator.py"),
        )
        result = self.service.process_message(_request(raw))

        self._assert_all_or_nothing(result)
        self.assertEqual(result.unexpected_paths, ["src/calculator.py"])
        self.assertEqual(result.created, [])
        self.assertEqual(result.updated, [])
        self.assertEqual(result.deleted, [])
        self.assertEqual(result.parse_errors, [])
        self.assertEqual(result.missing_paths, [])

    def test_failed_preflight_reports_no_expansions(self):
        tokenized = "<PUD>/src/calculator.py"
        self.files, self.service = _service({tokenized: "existing-content"})

        raw = _envelope(
            Show(path="src/calculator.py"),
            Create(["```python\ndef new_thing(): pass\n```"], path="src/calculator.py"),
        )
        result = self.service.process_message(_request(raw))

        self.assertEqual(result.unexpected_paths, ["src/calculator.py"])
        self.assertEqual(
            result.expanded,
            [],
            "A rejected round must not report shows the model never received as file bodies",
        )

    def test_reject_update_on_missing_path(self):
        raw = _envelope(
            Update(["```python\ndef ghost(): pass\n```"], path="src/ghost.py"),
        )
        result = self.service.process_message(_request(raw))

        self._assert_all_or_nothing(result)
        self.assertEqual(result.missing_paths, ["src/ghost.py"])
        self.assertEqual(result.created, [])
        self.assertEqual(result.updated, [])
        self.assertEqual(result.deleted, [])
        self.assertEqual(result.parse_errors, [])
        self.assertEqual(result.unexpected_paths, [])

    def test_reject_delete_on_missing_path(self):
        raw = _envelope(Delete(path="src/phantom.py"))
        result = self.service.process_message(_request(raw))

        self._assert_all_or_nothing(result)
        self.assertEqual(result.missing_paths, ["src/phantom.py"])
        self.assertEqual(result.created, [])
        self.assertEqual(result.updated, [])
        self.assertEqual(result.deleted, [])
        self.assertEqual(result.parse_errors, [])
        self.assertEqual(result.unexpected_paths, [])


class TestProcessMessageWireContract(unittest.TestCase):
    """process_message owns the flat {content, domain, prompt} contract."""

    def setUp(self):
        self.files, self.service = _service()

    def test_missing_content_rejected(self):
        with self.assertRaises(ValueError):
            self.service.process_message({})

    def test_non_dict_rejected(self):
        with self.assertRaises(ValueError):
            self.service.process_message("content")

    def test_domain_without_prompt_rejected(self):
        with self.assertRaises(ValueError):
            self.service.process_message({
                "content": "",
                "domain": {"name": "d", "prompts": [], "resolvers": []},
            })

    def test_prompt_without_domain_rejected(self):
        with self.assertRaises(ValueError):
            self.service.process_message({
                "content": "",
                "prompt": {"name": "p", "render": {"resolvers": []}},
            })

    def test_content_alone_applies_without_entities(self):
        raw = _envelope(
            Create(["```python\nx = 1\n```"], path="src/brand_new.py"),
        )
        result = self.service.process_message(_request(raw))

        self.assertEqual(result.created, ["src/brand_new.py"])
        self.assertIsNone(result.domain)
        self.assertIsNone(result.prompt)
        self.assertIsNone(result.harness_reply)


class TestIngestionServiceProseAdjacency(unittest.TestCase):

    def setUp(self):
        self.files, self.service = _service()

    def test_prose_adjacent_show_surfaces(self):
        raw = _envelope("Some prose ", Show(path="src/foo.py"))
        result = self.service.process_message(_request(raw))
        self.assertEqual(result.expanded, ["src/foo.py"])
        self.assertEqual(result.parse_errors, [])
        self.assertEqual(result.created, [])
        self.assertEqual(result.deleted, [])

    def test_prose_adjacent_create_surfaces(self):
        raw = _envelope(
            "Some prose ",
            Create(["x = 1"], path="src/foo.py"),
        )
        result = self.service.process_message(_request(raw))
        self.assertEqual(result.created, ["src/foo.py"])
        self.assertEqual(result.parse_errors, [])
        self.assertEqual(result.expanded, [])

    def test_prose_adjacent_delete_surfaces(self):
        tokenized = "<PUD>/src/foo.py"
        self.files, self.service = _service({tokenized: "existing-content"})

        raw = _envelope("Some prose ", Delete(path="src/foo.py"))
        result = self.service.process_message(_request(raw))
        self.assertEqual(result.deleted, ["src/foo.py"])
        self.assertEqual(result.parse_errors, [])

    def test_multiple_shows_on_one_line_surface(self):
        raw = _envelope(Show(path="a.py"), Show(path="b.py"))
        result = self.service.process_message(_request(raw))
        self.assertEqual(result.expanded, ["a.py", "b.py"])
        self.assertEqual(result.parse_errors, [])


class TestDocumentEditService(unittest.TestCase):

    def test_happy_path(self):
        files, service = _service({BACKLOG_PATH: "line1\nmarker\nold\nmarker\nend"})
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^marker", up_to=r"^marker", section="excerpt")

        raw = _envelope(
            DocumentEditSectioned(["new content"], name=BACKLOG_NAME, section="excerpt"),
        )
        result = service.process_message(_request(raw, [_file_entry(BACKLOG_PATH, spec)]))

        self.assertEqual(result.document_edits, [BACKLOG_NAME])
        self.assertEqual(result.document_edit_errors, [])
        self.assertEqual(result.created, [])
        self.assertEqual(result.updated, [])
        self.assertEqual(result.deleted, [])
        self.assertEqual(files._contents[BACKLOG_PATH], "line1\nmarker\nnew content\nmarker\nend")

    def test_discarded_tail_lines_preserved_in_head(self):
        files, service = _service({BACKLOG_PATH: "a\nb\nc\nd"})
        spec = e.TruncationSpec(tail_lines=2, from_line=None, up_to=None, section="tail")

        raw = _envelope(
            DocumentEditSectioned(["new content"], name=BACKLOG_NAME, section="tail"),
        )
        result = service.process_message(_request(raw, [_file_entry(BACKLOG_PATH, spec)]))

        self.assertEqual(result.document_edits, [BACKLOG_NAME])
        self.assertEqual(result.document_edit_errors, [])
        self.assertEqual(files._contents[BACKLOG_PATH], "a\nb\nnew content\n")

    def test_empty_newcontent_allowed(self):
        files, service = _service({BACKLOG_PATH: "line1\nmarker\nold\nmarker\nend"})
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^marker", up_to=r"^marker", section="excerpt")

        raw = _envelope(
            DocumentEditSectioned([], name=BACKLOG_NAME, section="excerpt"),
        )
        result = service.process_message(_request(raw, [_file_entry(BACKLOG_PATH, spec)]))

        self.assertEqual(result.document_edits, [BACKLOG_NAME])
        self.assertEqual(result.document_edit_errors, [])
        self.assertEqual(files._contents[BACKLOG_PATH], "line1\nmarker\nmarker\nend")

    def test_no_truncation_spec_replaces_whole_file(self):
        files, service = _service({BACKLOG_PATH: "line1\nline2\nline3"})

        raw = _envelope(
            DocumentEdit(["new content"], name=BACKLOG_NAME),
        )
        result = service.process_message(_request(raw, [_file_entry(BACKLOG_PATH)]))

        self.assertEqual(result.document_edits, [BACKLOG_NAME])
        self.assertEqual(result.document_edit_errors, [])
        self.assertEqual(files._contents[BACKLOG_PATH], "new content\n")

    def test_name_only_edit_reports_whole_document_target_error(self):
        files, service = _service({BACKLOG_PATH: "content"})
        spec = e.TruncationSpec(tail_lines=None, from_line=None, up_to=None, section="excerpt")

        raw = _envelope(
            DocumentEdit(["new content"], name=BACKLOG_NAME),
        )
        result = service.process_message(_request(raw, [_file_entry(BACKLOG_PATH, spec)]))

        self.assertEqual(result.document_edits, [])
        self.assertEqual(len(result.document_edit_errors), 1)
        self.assertIn("no whole-document target", result.document_edit_errors[0])
        self.assertIn("declares a truncation spec", result.document_edit_errors[0])

    def test_ambiguous_section_target_errors(self):
        files, service = _service({BACKLOG_PATH: "content"})
        spec_a = e.TruncationSpec(tail_lines=None, from_line=r"^a", up_to=r"^b", section="dup")
        spec_b = e.TruncationSpec(tail_lines=None, from_line=r"^c", up_to=r"^d", section="dup")

        raw = _envelope(
            DocumentEditSectioned(["new content"], name=BACKLOG_NAME, section="dup"),
        )
        result = service.process_message(_request(raw, [
            _file_entry(BACKLOG_PATH, spec_a),
            _file_entry(BACKLOG_PATH, spec_b),
        ]))

        self.assertEqual(result.document_edits, [])
        self.assertEqual(len(result.document_edit_errors), 1)
        self.assertIn("ambiguous", result.document_edit_errors[0])

    def test_section_not_declared_errors(self):
        files, service = _service({BACKLOG_PATH: "content"})
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^a", up_to=r"^b", section="history tail")

        raw = _envelope(
            DocumentEditSectioned(["new content"], name=BACKLOG_NAME, section="other"),
        )
        result = service.process_message(_request(raw, [_file_entry(BACKLOG_PATH, spec)]))

        self.assertEqual(result.document_edits, [])
        self.assertEqual(len(result.document_edit_errors), 1)
        self.assertIn("section", result.document_edit_errors[0])

    def test_name_only_edit_without_whole_document_target_errors(self):
        files, service = _service({BACKLOG_PATH: "content"})
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^a", up_to=r"^b", section="excerpt")

        raw = _envelope(
            DocumentEdit(["new content"], name=BACKLOG_NAME),
        )
        result = service.process_message(_request(raw, [_file_entry(BACKLOG_PATH, spec)]))

        self.assertEqual(result.document_edits, [])
        self.assertEqual(len(result.document_edit_errors), 1)

    def test_two_disjoint_section_edits_to_one_file_apply(self):
        content = "A\nm1\nx\nm1\nB\nm2\ny\nm2\nC"
        files, service = _service({BACKLOG_PATH: content})
        spec_one = e.TruncationSpec(tail_lines=None, from_line=r"^m1", up_to=r"^m1", section="one")
        spec_two = e.TruncationSpec(tail_lines=None, from_line=r"^m2", up_to=r"^m2", section="two")

        raw = _envelope(
            DocumentEditSectioned(["Y"], name=BACKLOG_NAME, section="two"),
            DocumentEditSectioned(["X"], name=BACKLOG_NAME, section="one"),
        )
        result = service.process_message(_request(raw, [
            _file_entry(BACKLOG_PATH, spec_one),
            _file_entry(BACKLOG_PATH, spec_two),
        ]))

        self.assertEqual(result.document_edit_errors, [])
        self.assertEqual(sorted(result.document_edits), [BACKLOG_NAME, BACKLOG_NAME])
        self.assertEqual(files._contents[BACKLOG_PATH], "A\nm1\nX\nm1\nB\nm2\nY\nm2\nC")

    def test_same_section_twice_rejected_as_overlap(self):
        files, service = _service({BACKLOG_PATH: "A\nm\nx\nm\nC"})
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^m", up_to=r"^m", section="excerpt")

        raw = _envelope(
            DocumentEditSectioned(["first"], name=BACKLOG_NAME, section="excerpt"),
            DocumentEditSectioned(["second"], name=BACKLOG_NAME, section="excerpt"),
        )
        result = service.process_message(_request(raw, [_file_entry(BACKLOG_PATH, spec)]))

        self.assertEqual(result.document_edits, [])
        self.assertTrue(len(result.document_edit_errors) >= 1)
        self.assertIn("overlap", "\n".join(result.document_edit_errors))
        self.assertEqual(files._writes, [])

    def test_no_domain_prompt_errors(self):
        files, service = _service({BACKLOG_PATH: "content"})

        raw = _envelope(
            DocumentEdit(["new content"], name=BACKLOG_NAME),
        )
        result = service.process_message(_request(raw))

        self.assertEqual(result.document_edits, [])
        self.assertEqual(len(result.document_edit_errors), 1)
        self.assertIn("no domain/prompt context", result.document_edit_errors[0])


class TestIngestionServiceContextRoundTrip(unittest.TestCase):
    """Every return — accepted or rejected — echoes the domain and prompt it was given."""

    def setUp(self):
        self.files, self.service = _service()

    def _assert_echoed(self, result: d.IngestApplyResult) -> None:
        self.assertIsNotNone(result.domain)
        self.assertIsNotNone(result.prompt)
        self.assertEqual(result.domain.name, "d")
        self.assertEqual(result.prompt.name, "p")
        self.assertEqual(result.prompt.expanded_paths, [])

    def test_parse_error_return_carries_context(self):
        raw = _envelope(
            _unclosed(Create(["```python\nx = 1\n```"], path="src/foo.py")),
        )
        result = self.service.process_message(_request(raw, []))

        self.assertEqual(len(result.parse_errors), 1)
        self._assert_echoed(result)

    def test_unexpected_path_return_carries_context(self):
        tokenized = "<PUD>/src/calculator.py"
        self.files, self.service = _service({tokenized: "existing-content"})

        raw = _envelope(
            Create(["```python\ndef new_thing(): pass\n```"], path="src/calculator.py"),
        )
        result = self.service.process_message(_request(raw, []))

        self.assertEqual(result.unexpected_paths, ["src/calculator.py"])
        self._assert_echoed(result)

    def test_missing_path_return_carries_context(self):
        raw = _envelope(
            Update(["```python\ndef ghost(): pass\n```"], path="src/ghost.py"),
        )
        result = self.service.process_message(_request(raw, []))

        self.assertEqual(result.missing_paths, ["src/ghost.py"])
        self._assert_echoed(result)

    def test_document_edit_error_return_carries_context(self):
        raw = _envelope(
            DocumentEdit(["new content"], name=BACKLOG_NAME),
        )
        result = self.service.process_message(_request(raw, []))

        self.assertEqual(len(result.document_edit_errors), 1)
        self._assert_echoed(result)

    def test_success_return_carries_context_without_harness_reply(self):
        raw = _envelope(
            Create(["```python\nx = 1\n```"], path="src/brand_new.py"),
        )
        result = self.service.process_message(_request(raw, []))

        self.assertEqual(result.created, ["src/brand_new.py"])
        self.assertEqual(result.document_edit_errors, [])
        self.assertIsNone(result.harness_reply)
        self._assert_echoed(result)