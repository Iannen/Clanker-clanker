import unittest

from backend.core import entities as e
from backend.core import engine_deps as d
from backend.render_pipeline.render_service import PromptServiceImpl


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

    def is_cwd_script_dir(self) -> bool:
        return False

    def get_file_paths(self, basepath_token: str, rel_roots: list[str], missing_ok: bool = False) -> set[str]:
        return set()

    def get_dir_manifest(self, basepath_token: str, rel_roots: list[str] | None = None) -> set[str]:
        return set()


def _service(contents: dict[str, str] | None = None) -> PromptServiceImpl:
    return PromptServiceImpl(files=StubDiskPort(contents))


# ── helpers ────────────────────────────────────────────────────────────


class MockRunTestNode:
    """Stand-in for a RunTests parser node with executed/test_output attrs."""

    def __init__(self, executed: bool = True, output: str = ""):
        self.executed = executed
        self.test_output = output


# ── tests ──────────────────────────────────────────────────────────────


class TestGenerateHarnessReply(unittest.TestCase):

    def setUp(self):
        self.service = _service()

    def test_empty_result_returns_none(self):
        res = d.CallResult(
            created=[], updated=[], deleted=[],
            missing_paths=[], unexpected_paths=[], errors=[],
        )
        reply = self.service.generate_harness_reply(res)
        self.assertIsNone(reply)

    def test_unexecuted_tests_only_returns_none(self):
        res = d.CallResult(
            created=[], updated=[], deleted=[],
            missing_paths=[], unexpected_paths=[], errors=[],
            run_tests=[MockRunTestNode(executed=False, output="should not appear")],
        )
        reply = self.service.generate_harness_reply(res)
        self.assertIsNone(reply)

    def test_expanded_paths_formatted_correctly(self):
        service = _service({"<PUD>/src/foo.py": "x = 1"})

        res = d.CallResult(
            created=[], updated=[], deleted=[],
            missing_paths=[], unexpected_paths=[], errors=[],
            expanded=["src/foo.py"],
        )
        reply = service.generate_harness_reply(res)

        self.assertIsNotNone(reply)
        self.assertIn('<file path="src/foo.py">', reply)
        self.assertIn("x = 1", reply)
        self.assertIn("</file path=\"src/foo.py\">", reply)

    def test_executed_test_output_included(self):
        res = d.CallResult(
            created=[], updated=[], deleted=[],
            missing_paths=[], unexpected_paths=[], errors=[],
            run_tests=[MockRunTestNode(executed=True, output="Tests passed.")],
        )
        reply = self.service.generate_harness_reply(res)

        self.assertIsNotNone(reply)
        self.assertIn("<test_output>", reply)
        self.assertIn("Tests passed.", reply)
        self.assertIn("</test_output>", reply)

    def test_expanded_and_tests_combined(self):
        service = _service({"<PUD>/src/foo.py": "x = 1"})

        res = d.CallResult(
            created=[], updated=[], deleted=[],
            missing_paths=[], unexpected_paths=[], errors=[],
            expanded=["src/foo.py"],
            run_tests=[MockRunTestNode(executed=True, output="All good")],
        )
        reply = service.generate_harness_reply(res)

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
            created=[], updated=[], deleted=[],
            missing_paths=[], unexpected_paths=[], errors=[],
            expanded=["src/missing.py"],
        )
        reply = service.generate_harness_reply(res)

        self.assertIsNotNone(reply)
        self.assertIn("<file path=\"src/missing.py\">", reply)
        self.assertIn("[could not read file:", reply)

    def test_multiple_expanded_paths_all_formatted(self):
        service = _service({
            "<PUD>/a.py": "aaa",
            "<PUD>/b.py": "bbb",
        })

        res = d.CallResult(
            created=[], updated=[], deleted=[],
            missing_paths=[], unexpected_paths=[], errors=[],
            expanded=["a.py", "b.py"],
        )
        reply = service.generate_harness_reply(res)

        self.assertIsNotNone(reply)
        self.assertIn('<file path="a.py">', reply)
        self.assertIn("aaa", reply)
        self.assertIn('<file path="b.py">', reply)
        self.assertIn("bbb", reply)

    def test_multiple_executed_tests_all_included(self):
        res = d.CallResult(
            created=[], updated=[], deleted=[],
            missing_paths=[], unexpected_paths=[], errors=[],
            run_tests=[
                MockRunTestNode(executed=True, output="first"),
                MockRunTestNode(executed=True, output="second"),
            ],
        )
        reply = self.service.generate_harness_reply(res)

        self.assertIsNotNone(reply)
        self.assertIn("first", reply)
        self.assertIn("second", reply)
        self.assertEqual(reply.count("<test_output>"), 2)

    def test_mixed_executed_and_unexecuted_tests(self):
        res = d.CallResult(
            created=[], updated=[], deleted=[],
            missing_paths=[], unexpected_paths=[], errors=[],
            run_tests=[
                MockRunTestNode(executed=True, output="included"),
                MockRunTestNode(executed=False, output="excluded"),
            ],
        )
        reply = self.service.generate_harness_reply(res)

        self.assertIsNotNone(reply)
        self.assertIn("included", reply)
        self.assertNotIn("excluded", reply)
        self.assertEqual(reply.count("<test_output>"), 1)

    def test_unified_errors_formatted_into_reply(self):
        res = d.CallResult(
            created=[], updated=[], deleted=[],
            missing_paths=[], unexpected_paths=[], errors=["Error one", "Error two"],
        )
        reply = self.service.generate_harness_reply(res)

        self.assertIsNotNone(reply)
        self.assertIn("Execution failed due to the following errors:\nError one\nError two", reply)