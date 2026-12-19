import unittest

from importlib import import_module

from backend.asset_ingestion import IngestionServiceImpl
from backend.core import engine_deps as d

_parser = import_module("backend.asset_ingestion.assistant_message_parser")
Create = _parser.Create
Update = _parser.Update
Delete = _parser.Delete
Show = _parser.Show
DocEdit = _parser.DocEdit
SectionEdit = _parser.SectionEdit
ToolCalls = _parser.ToolCalls


class StubDiskPort(d.DiskPort):
    """Minimal stub — the ingestion service no longer touches disk."""

    def __init__(self, contents: dict[str, str] | None = None):
        self._contents: dict[str, str] = dict(contents or {})

    def get_file_contents(self, tokenized_path: str) -> str:
        if tokenized_path in self._contents:
            return self._contents[tokenized_path]
        raise d.NoSuchFile from FileNotFoundError(f"Mock: {tokenized_path} not found")

    def create_dir(self, tokenized_path: str) -> None:
        pass

    def copy_file(self, from_path: str, to_path: str) -> None:
        pass

    def write_file(self, tokenized_path: str, content: str) -> None:
        pass

    def delete_file(self, tokenized_path: str) -> None:
        pass

    def is_target_clanker_path(self, target_token: str) -> bool:
        return False

    def get_file_paths(self, basepath_token: str, rel_roots: list[str], missing_ok: bool = False) -> set[str]:
        return set()

    def get_dir_manifest(self, basepath_token: str, rel_roots: list[str] | None = None) -> set[str]:
        return set()

    def get_project_directories(self) -> list[str]:
        return []

    def get_project_root(self, repo_name: str) -> str:
        return "/repos/repo"


class StubConfigParserPort(d.ConfigParserPort):
    def get_as_dict(self, raw_text: str) -> dict:
        return {}


def _service() -> IngestionServiceImpl:
    return IngestionServiceImpl(files=StubDiskPort(), cfg_ingestor=StubConfigParserPort())


def _envelope(*children) -> str:
    """Assemble a tool_calls envelope from node children."""
    calls = [child for child in children if not isinstance(child, str)]
    return ToolCalls(list(children), num_calls=str(len(calls))).reassemble()


def _request(content: str, doc_files: list[dict] | None = None) -> dict:
    """Build a wire body. domain and prompt are present together or absent together."""
    body: dict = {"content": content}
    if doc_files is None:
        return body

    body["repo_name"] = "repo"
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


class TestProcessMessageWireContract(unittest.TestCase):
    """process_message owns the flat {content, domain, prompt} contract.

    Validates wire-format rejection and correct deserialization into the
    (domain, prompt, tree) trio.  No disk mutation, no pre-flight checks,
    no show expansion, no document editing — those belong to the Executor.
    """

    def setUp(self):
        self.service = _service()

    # --- Rejection: missing required keys ---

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

    # --- Valid translation: content alone ---

    def test_content_alone_returns_trio_with_none_entities(self):
        raw = _envelope(Create(["```python\nx = 1\n```"], path="src/brand_new.py"))
        repo_name, domain, prompt, tree, error_count = self.service.process_message({"content": raw})

        self.assertIsNone(domain)
        self.assertIsNone(prompt)
        self.assertEqual(error_count, 0)
        creates = tree.get(Create)
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0].path, "src/brand_new.py")

    def test_empty_content_returns_empty_tree(self):
        repo_name, domain, prompt, tree, error_count = self.service.process_message({"content": ""})

        self.assertIsNone(domain)
        self.assertIsNone(prompt)
        self.assertEqual(error_count, 0)
        self.assertEqual(tree.get(Create), [])
        self.assertEqual(tree.get(Show), [])
        self.assertEqual(tree.get(Delete), [])

    def test_parse_errors_collected_in_tree_not_raised(self):
        """Malformed markup produces parse errors in the tree, not exceptions."""
        # The envelope opens and never closes — there is no closer to render, so
        # only the opening half goes through the helper. The truncated child tag
        # stays literal: the truncation is the subject of the test.
        raw = ToolCalls.render_open_tag(1) + '<create path="src/foo.py">'
        repo_name, domain, prompt, tree, error_count = self.service.process_message({"content": raw})

        self.assertIsNone(domain)
        self.assertIsNone(prompt)
        self.assertEqual(error_count, 0)
        self.assertTrue(len(tree.errs) > 0)

    # --- Valid translation: full payload ---

    def test_valid_full_payload_returns_trio(self):
        raw = _envelope(
            Create(["```python\nx = 1\n```"], path="src/foo.py"),
            Show(path="bar.py"),
        )
        repo_name, domain, prompt, tree, error_count = self.service.process_message(_request(raw, []))

        self.assertIsNotNone(domain)
        self.assertIsNotNone(prompt)
        self.assertEqual(domain.name, "d")
        self.assertEqual(prompt.name, "p")
        self.assertEqual(error_count, 0)

        creates = tree.get(Create)
        shows = tree.get(Show)
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0].path, "src/foo.py")
        self.assertEqual(len(shows), 1)
        self.assertEqual(shows[0].path, "bar.py")

    def test_all_tool_types_preserved_in_tree(self):
        raw = _envelope(
            Create(["x = 1"], path="a.py"),
            Update(["y = 2"], path="b.py"),
            Delete(path="c.py"),
            Show(path="d.py"),
        )
        repo_name, domain, prompt, tree, error_count = self.service.process_message(_request(raw, []))

        self.assertEqual(error_count, 0)
        self.assertEqual(len(tree.get(Create)), 1)
        self.assertEqual(len(tree.get(Update)), 1)
        self.assertEqual(len(tree.get(Delete)), 1)
        self.assertEqual(len(tree.get(Show)), 1)
        self.assertEqual(tree.get(Delete)[0].path, "c.py")
        self.assertEqual(tree.get(Show)[0].path, "d.py")

    def test_invalid_error_count_coerced_to_zero(self):
        raw = _envelope(Create(["x = 1"], path="a.py"))
        req = _request(raw, [])
        req["error_count"] = "not-an-integer"
        repo_name, domain, prompt, tree, error_count = self.service.process_message(req)
        self.assertEqual(error_count, 0)

    def test_string_error_count_coerced_to_int(self):
        raw = _envelope(Create(["x = 1"], path="a.py"))
        req = _request(raw, [])
        req["error_count"] = "2"
        repo_name, domain, prompt, tree, error_count = self.service.process_message(req)
        self.assertEqual(error_count, 2)