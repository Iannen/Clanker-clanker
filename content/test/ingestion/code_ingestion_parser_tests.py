import unittest

from backend.core import entities as e
from backend.asset_ingestion.ingestion_parser import IngestionParser


def _create_open(path: str) -> str:
    return e.Delims.open("create", path)


def _create_close() -> str:
    return e.Delims.close("create")


def _update_open(path: str) -> str:
    return e.Delims.open("update", path)


def _update_close() -> str:
    return e.Delims.close("update")


def _delete_tag(path: str) -> str:
    return e.Delims.self_close("delete", path)


def _document_edit_open(name: str) -> str:
    return f'<document_edit name="{name}">'


def _document_edit_close() -> str:
    return '</document_edit>'


class TestIngestionParser(unittest.TestCase):

    def setUp(self):
        self.parser = IngestionParser()

    def test_create(self):
        raw = "\n".join([
            _create_open("src/calculator.py"),
            "```python",
            "def add(a: int, b: int) -> int:",
            "    return a + b",
            "```",
            _create_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(
            result.creates,
            [("src/calculator.py", "def add(a: int, b: int) -> int:\n    return a + b")]
        )
        self.assertEqual(result.updates, [])
        self.assertEqual(result.deletes, [])
        self.assertEqual(result.errors, [])

    def test_update(self):
        raw = "\n".join([
            _update_open("src/calculator.py"),
            "```python",
            "def subtract(a: int, b: int) -> int:",
            "    return a - b",
            "```",
            _update_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [])
        self.assertEqual(
            result.updates,
            [("src/calculator.py", "def subtract(a: int, b: int) -> int:\n    return a - b")]
        )
        self.assertEqual(result.deletes, [])
        self.assertEqual(result.errors, [])

    def test_delete(self):
        raw = "\n".join([
            _delete_tag("src/old_calculator.py"),
            _delete_tag("tests/test_old_calculator.py"),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [])
        self.assertEqual(result.updates, [])
        self.assertEqual(
            result.deletes,
            ["src/old_calculator.py", "tests/test_old_calculator.py"]
        )
        self.assertEqual(result.errors, [])

    def test_missing_closer(self):
        raw = "\n".join([
            _create_open("src/foo.py"),
            "```python",
            "x = 1",
            "```",
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [])
        self.assertEqual(result.updates, [])
        self.assertEqual(result.deletes, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("create", result.errors[0])
        self.assertIn("src/foo.py", result.errors[0])

    def test_mismatched_closer_not_accepted(self):
        raw = "\n".join([
            _create_open("src/foo.py"),
            "```python",
            "x = 1",
            "```",
            _update_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [])
        self.assertEqual(result.updates, [])
        self.assertEqual(result.deletes, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("create", result.errors[0])
        self.assertIn("src/foo.py", result.errors[0])

    def test_prose_adjacent_show_parses(self):
        raw = 'Some prose <show path="src/foo.py"/>'
        result = self.parser.parse(raw)
        self.assertEqual(result.expanded, ["src/foo.py"])
        self.assertEqual(result.errors, [])

    def test_prose_adjacent_create_parses(self):
        raw = "\n".join([
            'Some prose <create path="src/foo.py">',
            "x = 1",
            _create_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [("src/foo.py", "x = 1")])
        self.assertEqual(result.errors, [])

    def test_malformed_known_verb_tag_errors(self):
        raw = '<create path="src/foo.py"'
        result = self.parser.parse(raw)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("create", result.errors[0])

    def test_div_is_content(self):
        raw = "\n".join([
            _create_open("src/foo.py"),
            "<div>",
            _create_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [("src/foo.py", "<div>")])
        self.assertEqual(result.errors, [])

    def test_fenced_with_language_string_strips(self):
        raw = "\n".join([
            _create_open("src/foo.py"),
            "```python",
            "x = 1",
            "```",
            _create_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [("src/foo.py", "x = 1")])
        self.assertEqual(result.errors, [])

    def test_fenced_zero_content_lines_allowed(self):
        raw = "\n".join([
            _create_open("src/foo.py"),
            "```python",
            "```",
            _create_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [("src/foo.py", "")])
        self.assertEqual(result.errors, [])

    def test_single_line_fence_errors(self):
        raw = "\n".join([
            _create_open("src/foo.py"),
            "```",
            _create_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("fence", result.errors[0])

    def test_empty_unfenced_content_allowed(self):
        raw = "\n".join([
            _create_open("src/foo.py"),
            _create_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [("src/foo.py", "")])
        self.assertEqual(result.errors, [])

    def test_one_sided_fence_opening_only_errors(self):
        raw = "\n".join([
            _create_open("src/foo.py"),
            "```python",
            "x = 1",
            _create_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("fence", result.errors[0])

    def test_one_sided_fence_closing_only_errors(self):
        raw = "\n".join([
            _create_open("src/foo.py"),
            "x = 1",
            "```",
            _create_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("fence", result.errors[0])

    def test_closing_fence_with_language_string_errors(self):
        raw = "\n".join([
            _create_open("src/foo.py"),
            "```python",
            "x = 1",
            "```python",
            _create_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("fence", result.errors[0])

    def test_nested_fence_preserved_at_clean_edges(self):
        raw = "\n".join([
            _create_open("src/foo.py"),
            "x = 1",
            "```",
            "y = 2",
            "```",
            "z = 3",
            _create_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [("src/foo.py", "x = 1\n```\ny = 2\n```\nz = 3")])
        self.assertEqual(result.errors, [])

    def test_empty_content_allowed(self):
        raw = "\n".join([
            _create_open("src/foo.py"),
            "",
            "   ",
            _create_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.creates, [("src/foo.py", "")])
        self.assertEqual(result.errors, [])

    def test_document_edit(self):
        raw = "\n".join([
            _document_edit_open("backlog.backlog"),
            "new content",
            _document_edit_close(),
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.document_edits, [("backlog.backlog", "new content")])
        self.assertEqual(result.errors, [])

    def test_document_edit_unclosed(self):
        raw = "\n".join([
            _document_edit_open("backlog.backlog"),
            "new content",
        ])
        result = self.parser.parse(raw)
        self.assertEqual(result.document_edits, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("document_edit", result.errors[0])

    def test_document_edit_malformed(self):
        raw = '<document_edit name="backlog.backlog"'
        result = self.parser.parse(raw)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("document_edit", result.errors[0])