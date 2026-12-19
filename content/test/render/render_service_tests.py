import unittest

from importlib import import_module

from backend.core import entities as e
from backend.core import engine_deps as d
from backend.render_pipeline.render_service import PromptServiceImpl

_parser = import_module("backend.asset_ingestion.assistant_message_parser")


# ── stubs ──────────────────────────────────────────────────────────────


class StubDiskPort(d.DiskPort):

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


def _service(contents: dict[str, str] | None = None) -> PromptServiceImpl:
    return PromptServiceImpl(files=StubDiskPort(contents))


def _mock_run_tests(output: str):
    node = _parser.RunTests.__new__(_parser.RunTests)
    node.test_output = output
    return node


# ── tests ──────────────────────────────────────────────────────────────


class TestGenerateHarnessReply(unittest.TestCase):

    def setUp(self):
        self.service = _service()

    def test_empty_result_returns_none(self):
        res = d.CallResult()
        reply = self.service.generate_harness_reply("repo", res)
        self.assertIsNone(reply)

    def test_errors_formatted_correctly(self):
        show_node = _parser.Show(path="src/foo.py")
        create_node = _parser.Create(["c"], path="src/bar.py")
        res = d.CallResult(
            errors=[
                _parser.PathNotInMetaError(show_node),
                _parser.WrongToolCallError(create_node),
                "plain string error"
            ]
        )
        reply = self.service.generate_harness_reply("repo", res)

        self.assertIsNotNone(reply)
        expected = (
            "show 'src/foo.py': path not in permitted meta set\n\n"
            "create 'src/bar.py': path already exists (create target)\n\n"
            "plain string error"
        )
        self.assertEqual(reply, expected)

    def test_expanded_paths_formatted_correctly(self):
        service = _service({"<PROJECTS>/repo/src/foo.py": "x = 1"})

        res = d.CallResult(
            valids=[_parser.Show(path="src/foo.py")]
        )
        reply = service.generate_harness_reply("repo", res)

        self.assertIsNotNone(reply)
        self.assertIn('<file path="src/foo.py">', reply)
        self.assertIn("x = 1", reply)
        self.assertIn('</file path="src/foo.py">', reply)

    def test_executed_test_output_included(self):
        res = d.CallResult(
            valids=[_mock_run_tests("Tests passed.")]
        )
        reply = self.service.generate_harness_reply("repo", res)

        self.assertIsNotNone(reply)
        self.assertIn("<test_output>", reply)
        self.assertIn("Tests passed.", reply)
        self.assertIn("</test_output>", reply)

    def test_expanded_and_tests_combined(self):
        service = _service({"<PROJECTS>/repo/src/foo.py": "x = 1"})

        res = d.CallResult(
            valids=[
                _parser.Show(path="src/foo.py"),
                _mock_run_tests("All good")
            ]
        )
        reply = service.generate_harness_reply("repo", res)

        self.assertIsNotNone(reply)
        self.assertIn('<file path="src/foo.py">', reply)
        self.assertIn("x = 1", reply)
        self.assertIn("<test_output>", reply)
        self.assertIn("All good", reply)
        # file block should come before test output
        file_pos = reply.index("<file path=")
        test_pos = reply.index("<test_output>")
        self.assertLess(file_pos, test_pos)

    def test_unreadable_expanded_file_shows_error_body(self):
        service = _service()  # no files on disk

        res = d.CallResult(
            valids=[_parser.Show(path="src/missing.py")]
        )
        reply = service.generate_harness_reply("repo", res)

        self.assertIsNotNone(reply)
        self.assertIn("[could not read file:", reply)

    def test_multiple_expanded_paths_all_formatted(self):
        service = _service({
            "<PROJECTS>/repo/a.py": "aaa",
            "<PROJECTS>/repo/b.py": "bbb",
        })

        res = d.CallResult(
            valids=[
                _parser.Show(path="a.py"),
                _parser.Show(path="b.py")
            ]
        )
        reply = service.generate_harness_reply("repo", res)

        self.assertIsNotNone(reply)
        self.assertIn('<file path="a.py">', reply)
        self.assertIn("aaa", reply)
        self.assertIn('<file path="b.py">', reply)
        self.assertIn("bbb", reply)

    def test_multiple_executed_tests_all_included(self):
        res = d.CallResult(
            valids=[
                _mock_run_tests("first"),
                _mock_run_tests("second")
            ]
        )
        reply = self.service.generate_harness_reply("repo", res)

        self.assertIsNotNone(reply)
        self.assertIn("first", reply)
        self.assertIn("second", reply)
        self.assertEqual(reply.count("<test_output>"), 2)

    def test_no_ops_formatted_correctly(self):
        res = d.CallResult(
            no_ops=[_parser.Show(path="src/foo.py")]
        )
        reply = self.service.generate_harness_reply("repo", res)
        self.assertIsNotNone(reply)
        self.assertEqual(reply, "show 'src/foo.py': file unchanged, no new content provided.")

    def test_mutations_formatted_correctly(self):
        res = d.CallResult(
            valids=[
                _parser.Create(["c"], path="c.py"),
                _parser.Update(["u"], path="u.py"),
                _parser.Delete(path="d.py"),
                _parser.DocEdit(["de"], doc_name="doc"),
                _parser.SectionEdit(["se"], doc_name="doc", section_header="sec"),
            ]
        )
        reply = self.service.generate_harness_reply("repo", res)
        expected = (
            "create 'c.py': file successfully created.\n\n"
            "update 'u.py': file successfully updated.\n\n"
            "delete 'd.py': file successfully deleted.\n\n"
            "doc_edit 'doc': document successfully edited.\n\n"
            "section_edit 'doc' (section 'sec'): section successfully edited."
        )
        self.assertEqual(reply, expected)