import re
import unittest

from importlib import import_module

from backend.core import entities as e
from backend.core import engine_deps as d
from backend.asset_ingestion import IngestionServiceImpl


_parser = import_module("backend.asset_ingestion.assistant_message_parser")
Create = _parser.Create
Update = _parser.Update
Delete = _parser.Delete
DocumentEdit = _parser.DocumentEdit
DocumentEditSectioned = _parser.DocumentEditSectioned


class MockDiskPort(d.DiskPort):
    def __init__(self, existing_paths: set[str] | None = None):
        self._existing: set[str] = existing_paths or set()
        self._writes: list[tuple[str, str]] = []
        self._deletes: list[str] = []

    def get_file_contents(self, tokenized_path: str) -> str:
        if tokenized_path in self._existing:
            return "existing-content"
        raise d.NoSuchFile from FileNotFoundError(f"Mock: {tokenized_path} not found")

    def create_dir(self, tokenized_path) -> None:
        pass

    def copy_file(self, from_path: str, to_path: str) -> None:
        pass

    def write_file(self, tokenized_path: str, content: str) -> None:
        self._writes.append((tokenized_path, content))

    def delete_file(self, tokenized_path: str) -> None:
        self._deletes.append(tokenized_path)

    def is_cwd_script_dir(self) -> bool:
        return False

    def get_file_paths(self, basepath_token: str, rel_roots: list[str], missing_ok: bool = False) -> set[str]:
        return set()

    def get_dir_manifest(self, basepath_token: str, rel_roots: list[str] | None = None) -> set[str]:
        return set()


class ContentDiskPort(d.DiskPort):
    def __init__(self, contents: dict[str, str]):
        self._contents = contents
        self._writes: list[tuple[str, str]] = []

    def get_file_contents(self, tokenized_path: str) -> str:
        if tokenized_path in self._contents:
            return self._contents[tokenized_path]
        raise d.NoSuchFile from FileNotFoundError(f"Mock: {tokenized_path} not found")

    def create_dir(self, tokenized_path) -> None:
        pass

    def copy_file(self, from_path: str, to_path: str) -> None:
        pass

    def write_file(self, tokenized_path: str, content: str) -> None:
        self._writes.append((tokenized_path, content))
        self._contents[tokenized_path] = content

    def delete_file(self, tokenized_path: str) -> None:
        pass

    def is_cwd_script_dir(self) -> bool:
        return False

    def get_file_paths(self, basepath_token: str, rel_roots: list[str], missing_ok: bool = False) -> set[str]:
        return set()

    def get_dir_manifest(self, basepath_token: str, rel_roots: list[str] | None = None) -> set[str]:
        return set()


class StubConfigParserPort(d.ConfigParserPort):
    def get_as_dict(self, raw_text: str) -> dict:
        return {}


def _create_open(path: str) -> str:
    return Create.build_pattern("OPEN", (path,))


def _create_close(path: str) -> str:
    return Create.build_pattern("CLOSE", (path,))


def _update_open(path: str) -> str:
    return Update.build_pattern("OPEN", (path,))


def _update_close(path: str) -> str:
    return Update.build_pattern("CLOSE", (path,))


def _delete_tag(path: str) -> str:
    return Delete.build_pattern("SELF_CLOSING", (path,))


def _document_edit_open(name: str) -> str:
    return DocumentEdit.build_pattern("OPEN", (name,))


def _document_edit_close(name: str) -> str:
    return DocumentEdit.build_pattern("CLOSE", (name,))


def _document_edit_sectioned_open(name: str, section: str) -> str:
    return DocumentEditSectioned.build_pattern("OPEN", (name, section))


def _document_edit_sectioned_close(name: str, section: str) -> str:
    return DocumentEditSectioned.build_pattern("CLOSE", (name, section))


_ENVELOPE_TAG_RE = re.compile(r"<(?:create|update|document_edit|delete|show) ")


def _wrap(raw: str) -> str:
    num_calls = len(_ENVELOPE_TAG_RE.findall(raw))
    return (
        f'<tool_calls num_calls="{num_calls}">'
        f"{raw}"
        f'</tool_calls num_calls="{num_calls}">'
    )


class TestIngestionServiceRejection(unittest.TestCase):

    def setUp(self):
        self.files = MockDiskPort()
        self.service = IngestionServiceImpl(files=self.files, cfg_ingestor=StubConfigParserPort())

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
        raw = _wrap("\n".join([
            _create_open("src/foo.py"),
            "```python",
            "x = 1",
            "```",
        ]))
        result = self.service.apply_file_changes(raw)

        self._assert_all_or_nothing(result)
        self.assertEqual(len(result.parse_errors), 1)
        self.assertIn("create", result.parse_errors[0])
        self.assertIn("src/foo.py", result.parse_errors[0])
        self.assertEqual(result.created, [])
        self.assertEqual(result.updated, [])
        self.assertEqual(result.deleted, [])
        self.assertEqual(result.missing_paths, [])
        self.assertEqual(result.unexpected_paths, [])

    def test_reject_create_on_existing_path(self):
        tokenized = "<PUD>/src/calculator.py"
        self.files = MockDiskPort(existing_paths={tokenized})
        self.service = IngestionServiceImpl(files=self.files, cfg_ingestor=StubConfigParserPort())

        raw = _wrap("\n".join([
            _create_open("src/calculator.py"),
            "```python",
            "def new_thing(): pass",
            "```",
            _create_close("src/calculator.py"),
        ]))
        result = self.service.apply_file_changes(raw)

        self._assert_all_or_nothing(result)
        self.assertEqual(result.unexpected_paths, ["src/calculator.py"])
        self.assertEqual(result.created, [])
        self.assertEqual(result.updated, [])
        self.assertEqual(result.deleted, [])
        self.assertEqual(result.parse_errors, [])
        self.assertEqual(result.missing_paths, [])

    def test_reject_update_on_missing_path(self):
        raw = _wrap("\n".join([
            _update_open("src/ghost.py"),
            "```python",
            "def ghost(): pass",
            "```",
            _update_close("src/ghost.py"),
        ]))
        result = self.service.apply_file_changes(raw)

        self._assert_all_or_nothing(result)
        self.assertEqual(result.missing_paths, ["src/ghost.py"])
        self.assertEqual(result.created, [])
        self.assertEqual(result.updated, [])
        self.assertEqual(result.deleted, [])
        self.assertEqual(result.parse_errors, [])
        self.assertEqual(result.unexpected_paths, [])

    def test_reject_delete_on_missing_path(self):
        raw = _wrap(_delete_tag("src/phantom.py"))
        result = self.service.apply_file_changes(raw)

        self._assert_all_or_nothing(result)
        self.assertEqual(result.missing_paths, ["src/phantom.py"])
        self.assertEqual(result.created, [])
        self.assertEqual(result.updated, [])
        self.assertEqual(result.deleted, [])
        self.assertEqual(result.parse_errors, [])
        self.assertEqual(result.unexpected_paths, [])


class TestIngestionServiceProseAdjacency(unittest.TestCase):

    def setUp(self):
        self.files = MockDiskPort()
        self.service = IngestionServiceImpl(files=self.files, cfg_ingestor=StubConfigParserPort())

    def test_prose_adjacent_show_surfaces(self):
        raw = _wrap('Some prose <show path="src/foo.py"/>')
        result = self.service.apply_file_changes(raw)
        self.assertEqual(result.expanded, ["src/foo.py"])
        self.assertEqual(result.parse_errors, [])
        self.assertEqual(result.created, [])
        self.assertEqual(result.deleted, [])

    def test_prose_adjacent_create_surfaces(self):
        raw = _wrap("\n".join([
            'Some prose <create path="src/foo.py">',
            "x = 1",
            _create_close("src/foo.py"),
        ]))
        result = self.service.apply_file_changes(raw)
        self.assertEqual(result.created, ["src/foo.py"])
        self.assertEqual(result.parse_errors, [])
        self.assertEqual(result.expanded, [])

    def test_prose_adjacent_delete_surfaces(self):
        tokenized = "<PUD>/src/foo.py"
        self.files = MockDiskPort(existing_paths={tokenized})
        self.service = IngestionServiceImpl(files=self.files, cfg_ingestor=StubConfigParserPort())
        raw = _wrap('Some prose <delete path="src/foo.py"/>')
        result = self.service.apply_file_changes(raw)
        self.assertEqual(result.deleted, ["src/foo.py"])
        self.assertEqual(result.parse_errors, [])

    def test_multiple_shows_on_one_line_surface(self):
        raw = _wrap('<show path="a.py"/><show path="b.py"/>')
        result = self.service.apply_file_changes(raw)
        self.assertEqual(result.expanded, ["a.py", "b.py"])
        self.assertEqual(result.parse_errors, [])


class TestDocumentEditService(unittest.TestCase):

    def _make_domain_prompt(self, file_obj):
        filelist = e.Filelist(name="fl", files=[file_obj])
        resolver = e.MultiDocResolver(anchor="docs", files=filelist)
        prompt = e.Prompt(name="p", render=e.Render(resolvers=[resolver], inherit_domain=False))
        domain = e.Domain(name="d", prompts=[prompt], resolvers=[])
        return domain, prompt

    def test_happy_path(self):
        path = "<PUD>/.clanker/progress-documentation/backlog.backlog"
        files = ContentDiskPort({path: "line1\nmarker\nold\nmarker\nend"})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^marker", up_to=r"^marker", section="excerpt")
        file_obj = e.File(name="backlog.backlog", truncation_spec=spec, path=path)
        domain, prompt = self._make_domain_prompt(file_obj)

        raw = _wrap("\n".join([
            _document_edit_sectioned_open("backlog.backlog", "excerpt"),
            "new content",
            _document_edit_sectioned_close("backlog.backlog", "excerpt"),
        ]))
        result = service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.document_edits, ["backlog.backlog"])
        self.assertEqual(result.document_edit_errors, [])
        self.assertEqual(result.created, [])
        self.assertEqual(result.updated, [])
        self.assertEqual(result.deleted, [])
        self.assertEqual(files._contents[path], "line1\nmarker\nnew content\nmarker\nend")

    def test_markers_remain(self):
        path = "<PUD>/.clanker/progress-documentation/backlog.backlog"
        files = ContentDiskPort({path: "start\nmarker\nold\nmarker\nend"})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^marker", up_to=r"^marker", section="excerpt")
        file_obj = e.File(name="backlog.backlog", truncation_spec=spec, path=path)
        domain, prompt = self._make_domain_prompt(file_obj)

        raw = _wrap("\n".join([
            _document_edit_sectioned_open("backlog.backlog", "excerpt"),
            "new content",
            _document_edit_sectioned_close("backlog.backlog", "excerpt"),
        ]))
        result = service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.document_edits, ["backlog.backlog"])
        self.assertIn("marker", files._contents[path])

    def test_discarded_tail_lines_preserved_in_head(self):
        path = "<PUD>/.clanker/progress-documentation/backlog.backlog"
        files = ContentDiskPort({path: "a\nb\nc\nd"})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        spec = e.TruncationSpec(tail_lines=2, from_line=None, up_to=None, section="tail")
        file_obj = e.File(name="backlog.backlog", truncation_spec=spec, path=path)
        domain, prompt = self._make_domain_prompt(file_obj)

        raw = _wrap("\n".join([
            _document_edit_sectioned_open("backlog.backlog", "tail"),
            "new content",
            _document_edit_sectioned_close("backlog.backlog", "tail"),
        ]))
        result = service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.document_edits, ["backlog.backlog"])
        self.assertEqual(result.document_edit_errors, [])
        self.assertEqual(files._contents[path], "a\nb\nnew content\n")

    def test_empty_newcontent_allowed(self):
        path = "<PUD>/.clanker/progress-documentation/backlog.backlog"
        files = ContentDiskPort({path: "line1\nmarker\nold\nmarker\nend"})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^marker", up_to=r"^marker", section="excerpt")
        file_obj = e.File(name="backlog.backlog", truncation_spec=spec, path=path)
        domain, prompt = self._make_domain_prompt(file_obj)

        raw = _wrap("\n".join([
            _document_edit_sectioned_open("backlog.backlog", "excerpt"),
            _document_edit_sectioned_close("backlog.backlog", "excerpt"),
        ]))
        result = service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.document_edits, ["backlog.backlog"])
        self.assertEqual(result.document_edit_errors, [])
        self.assertEqual(files._contents[path], "line1\nmarker\nmarker\nend")

    def test_duplicate_isolated_pieces_no_longer_error(self):
        path = "<PUD>/.clanker/progress-documentation/backlog.backlog"
        files = ContentDiskPort({path: "a\nb\nc\nd"})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        spec = e.TruncationSpec(tail_lines=2, from_line=None, up_to=None, section="tail")
        file_obj = e.File(name="backlog.backlog", truncation_spec=spec, path=path)
        domain, prompt = self._make_domain_prompt(file_obj)

        raw = _wrap("\n".join([
            _document_edit_sectioned_open("backlog.backlog", "tail"),
            "new content",
            _document_edit_sectioned_close("backlog.backlog", "tail"),
        ]))
        result = service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.document_edits, ["backlog.backlog"])
        self.assertEqual(result.document_edit_errors, [])

    def test_no_truncation_spec_replaces_whole_file(self):
        path = "<PUD>/.clanker/progress-documentation/backlog.backlog"
        files = ContentDiskPort({path: "line1\nline2\nline3"})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        file_obj = e.File(name="backlog.backlog", truncation_spec=None, path=path)
        domain, prompt = self._make_domain_prompt(file_obj)

        raw = _wrap("\n".join([
            _document_edit_open("backlog.backlog"),
            "new content",
            _document_edit_close("backlog.backlog"),
        ]))
        result = service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.document_edits, ["backlog.backlog"])
        self.assertEqual(result.document_edit_errors, [])
        self.assertEqual(files._contents[path], "new content\n")

    def test_missing_target_errors(self):
        path = "<PUD>/.clanker/progress-documentation/backlog.backlog"
        files = ContentDiskPort({path: "content"})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        spec = e.TruncationSpec(tail_lines=None, from_line=None, up_to=None, section="excerpt")
        file_obj = e.File(name="other.backlog", truncation_spec=spec, path=path)
        domain, prompt = self._make_domain_prompt(file_obj)

        raw = _wrap("\n".join([
            _document_edit_open("backlog.backlog"),
            "new content",
            _document_edit_close("backlog.backlog"),
        ]))
        result = service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.document_edits, [])
        self.assertEqual(len(result.document_edit_errors), 1)
        self.assertIn("no matching", result.document_edit_errors[0])

    def test_ambiguous_section_target_errors(self):
        path = "<PUD>/.clanker/progress-documentation/backlog.backlog"
        files = ContentDiskPort({path: "content"})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        spec_a = e.TruncationSpec(tail_lines=None, from_line=r"^a", up_to=r"^b", section="dup")
        spec_b = e.TruncationSpec(tail_lines=None, from_line=r"^c", up_to=r"^d", section="dup")
        file_a = e.File(name="backlog.backlog", truncation_spec=spec_a, path=path)
        file_b = e.File(name="backlog.backlog", truncation_spec=spec_b, path=path)
        filelist = e.Filelist(name="fl", files=[file_a, file_b])
        resolver = e.MultiDocResolver(anchor="docs", files=filelist)
        prompt = e.Prompt(name="p", render=e.Render(resolvers=[resolver], inherit_domain=False))
        domain = e.Domain(name="d", prompts=[prompt], resolvers=[])

        raw = _wrap("\n".join([
            _document_edit_sectioned_open("backlog.backlog", "dup"),
            "new content",
            _document_edit_sectioned_close("backlog.backlog", "dup"),
        ]))
        result = service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.document_edits, [])
        self.assertEqual(len(result.document_edit_errors), 1)
        self.assertIn("ambiguous", result.document_edit_errors[0])

    def test_section_not_declared_errors(self):
        path = "<PUD>/.clanker/progress-documentation/backlog.backlog"
        files = ContentDiskPort({path: "content"})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^a", up_to=r"^b", section="history tail")
        file_obj = e.File(name="backlog.backlog", truncation_spec=spec, path=path)
        domain, prompt = self._make_domain_prompt(file_obj)

        raw = _wrap("\n".join([
            _document_edit_sectioned_open("backlog.backlog", "other"),
            "new content",
            _document_edit_sectioned_close("backlog.backlog", "other"),
        ]))
        result = service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.document_edits, [])
        self.assertEqual(len(result.document_edit_errors), 1)
        self.assertIn("section", result.document_edit_errors[0])

    def test_name_only_edit_without_whole_document_target_errors(self):
        path = "<PUD>/.clanker/progress-documentation/backlog.backlog"
        files = ContentDiskPort({path: "content"})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^a", up_to=r"^b", section="excerpt")
        file_obj = e.File(name="backlog.backlog", truncation_spec=spec, path=path)
        domain, prompt = self._make_domain_prompt(file_obj)

        raw = _wrap("\n".join([
            _document_edit_open("backlog.backlog"),
            "new content",
            _document_edit_close("backlog.backlog"),
        ]))
        result = service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.document_edits, [])
        self.assertEqual(len(result.document_edit_errors), 1)

    def test_two_disjoint_section_edits_to_one_file_apply(self):
        path = "<PUD>/.clanker/progress-documentation/backlog.backlog"
        content = "A\nm1\nx\nm1\nB\nm2\ny\nm2\nC"
        files = ContentDiskPort({path: content})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        spec_one = e.TruncationSpec(tail_lines=None, from_line=r"^m1", up_to=r"^m1", section="one")
        spec_two = e.TruncationSpec(tail_lines=None, from_line=r"^m2", up_to=r"^m2", section="two")
        file_one = e.File(name="backlog.backlog", truncation_spec=spec_one, path=path)
        file_two = e.File(name="backlog.backlog", truncation_spec=spec_two, path=path)
        filelist = e.Filelist(name="fl", files=[file_one, file_two])
        resolver = e.MultiDocResolver(anchor="docs", files=filelist)
        prompt = e.Prompt(name="p", render=e.Render(resolvers=[resolver], inherit_domain=False))
        domain = e.Domain(name="d", prompts=[prompt], resolvers=[])

        raw = _wrap("\n".join([
            _document_edit_sectioned_open("backlog.backlog", "two"),
            "Y",
            _document_edit_sectioned_close("backlog.backlog", "two"),
            _document_edit_sectioned_open("backlog.backlog", "one"),
            "X",
            _document_edit_sectioned_close("backlog.backlog", "one"),
        ]))
        result = service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.document_edit_errors, [])
        self.assertEqual(sorted(result.document_edits), ["backlog.backlog", "backlog.backlog"])
        self.assertEqual(files._contents[path], "A\nm1\nX\nm1\nB\nm2\nY\nm2\nC")

    def test_same_section_twice_rejected_as_overlap(self):
        path = "<PUD>/.clanker/progress-documentation/backlog.backlog"
        files = ContentDiskPort({path: "A\nm\nx\nm\nC"})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^m", up_to=r"^m", section="excerpt")
        file_obj = e.File(name="backlog.backlog", truncation_spec=spec, path=path)
        domain, prompt = self._make_domain_prompt(file_obj)

        raw = _wrap("\n".join([
            _document_edit_sectioned_open("backlog.backlog", "excerpt"),
            "first",
            _document_edit_sectioned_close("backlog.backlog", "excerpt"),
            _document_edit_sectioned_open("backlog.backlog", "excerpt"),
            "second",
            _document_edit_sectioned_close("backlog.backlog", "excerpt"),
        ]))
        result = service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.document_edits, [])
        self.assertTrue(len(result.document_edit_errors) >= 1)
        self.assertIn("overlap", "\n".join(result.document_edit_errors))
        self.assertEqual(files._writes, [])

    def test_no_domain_prompt_errors(self):
        files = ContentDiskPort({"<PUD>/.clanker/progress-documentation/backlog.backlog": "content"})
        service = IngestionServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())

        raw = _wrap("\n".join([
            _document_edit_open("backlog.backlog"),
            "new content",
            _document_edit_close("backlog.backlog"),
        ]))
        result = service.apply_file_changes(raw)

        self.assertEqual(result.document_edits, [])
        self.assertEqual(len(result.document_edit_errors), 1)
        self.assertIn("no domain/prompt context", result.document_edit_errors[0])


class TestIngestionServiceContextRoundTrip(unittest.TestCase):
    """Every return — accepted or rejected — hands back the domain and prompt it was given."""

    def setUp(self):
        self.files = MockDiskPort()
        self.service = IngestionServiceImpl(files=self.files, cfg_ingestor=StubConfigParserPort())

    @staticmethod
    def _ctx():
        resolver = e.MultiDocResolver(anchor="docs", files=e.Filelist(name="fl", files=[]))
        prompt = e.Prompt(name="p", render=e.Render(resolvers=[resolver], inherit_domain=False))
        domain = e.Domain(name="d", prompts=[prompt], resolvers=[])
        return domain, prompt

    def test_parse_error_return_carries_context(self):
        domain, prompt = self._ctx()
        raw = _wrap("\n".join([
            _create_open("src/foo.py"),
            "```python",
            "x = 1",
            "```",
        ]))
        result = self.service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(len(result.parse_errors), 1)
        self.assertIs(result.domain, domain)
        self.assertIs(result.prompt, prompt)

    def test_unexpected_path_return_carries_context(self):
        tokenized = "<PUD>/src/calculator.py"
        self.files = MockDiskPort(existing_paths={tokenized})
        self.service = IngestionServiceImpl(files=self.files, cfg_ingestor=StubConfigParserPort())
        domain, prompt = self._ctx()

        raw = _wrap("\n".join([
            _create_open("src/calculator.py"),
            "```python",
            "def new_thing(): pass",
            "```",
            _create_close("src/calculator.py"),
        ]))
        result = self.service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.unexpected_paths, ["src/calculator.py"])
        self.assertIs(result.domain, domain)
        self.assertIs(result.prompt, prompt)

    def test_missing_path_return_carries_context(self):
        domain, prompt = self._ctx()
        raw = _wrap("\n".join([
            _update_open("src/ghost.py"),
            "```python",
            "def ghost(): pass",
            "```",
            _update_close("src/ghost.py"),
        ]))
        result = self.service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.missing_paths, ["src/ghost.py"])
        self.assertIs(result.domain, domain)
        self.assertIs(result.prompt, prompt)

    def test_document_edit_error_return_carries_context(self):
        domain, prompt = self._ctx()
        raw = _wrap("\n".join([
            _document_edit_open("backlog.backlog"),
            "new content",
            _document_edit_close("backlog.backlog"),
        ]))
        result = self.service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(len(result.document_edit_errors), 1)
        self.assertIs(result.domain, domain)
        self.assertIs(result.prompt, prompt)

    def test_success_return_carries_context_without_harness_reply(self):
        domain, prompt = self._ctx()
        raw = _wrap("\n".join([
            _create_open("src/brand_new.py"),
            "```python",
            "x = 1",
            "```",
            _create_close("src/brand_new.py"),
        ]))
        result = self.service.apply_file_changes(raw, domain=domain, prompt=prompt)

        self.assertEqual(result.created, ["src/brand_new.py"])
        self.assertEqual(result.document_edit_errors, [])
        self.assertIsNone(result.harness_reply)
        self.assertIs(result.domain, domain)
        self.assertIs(result.prompt, prompt)