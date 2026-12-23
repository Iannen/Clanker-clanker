"""Executor dispatch coverage for the read-side git tags.

This package deliberately does not re-test the reader: git_read_tests.py already
exercises GitCliReader against real repositories. What is asserted here is the
wiring around it — that a tag reaches the right port method, that the executor
owns path validation, that ref rejection is reported on the node rather than as a
round error, and that a failed read does not disturb the all-or-nothing invariant.

The happy paths build throwaway repositories with `git init`, so they skip when
git is unavailable. The rejection paths patch GitCliReader._run to raise, which
proves the guard fired before any subprocess call rather than merely that an error
message looks right.

Recorded findings from the item that repaired this module:

  ExecutorServiceImpl.execute returns tuple[CallResult, int] — a two-tuple. The
  two test classes therefore differ in what their _run helpers hand back: the
  dispatch class expands the tree as a third value for readability, the validation
  class does not. Call sites must match their own class, not the other one.

  Two duplicate Create calls on one unwritten path are not a structural error.
  handle_path_tcs fingerprints each path against disk, and nothing is written
  until after validation, so both calls see fp is None and both land in valids.
  A genuine structural error has to come from a node the executor can reject
  outright — an unresolved doc_edit, or a path edit with no catalogue to check.
"""

import shutil
import subprocess
import tempfile
import unittest
from importlib import import_module
from pathlib import Path
from unittest import mock

from backend.core import engine_deps as d
from backend.executor.executor_service import ExecutorServiceImpl
from backend.executor.git_ops import GitCliReader

from stubs import StubDiskPort

_parser = import_module("backend.asset_ingestion.assistant_message_parser")
ParseResult = _parser.ParseResult
ToolCalls = _parser.ToolCalls
Create = _parser.Create
DocEdit = _parser.DocEdit
GitStatus = _parser.GitStatus
GitBranches = _parser.GitBranches
GitDiff = _parser.GitDiff
GitCanMerge = _parser.GitCanMerge
GitCanRebase = _parser.GitCanRebase

REPO_NAME = "repo"
GIT = shutil.which("git")


class StubConfigParserPort(d.ConfigParserPort):
    def get_as_dict(self, raw_text: str) -> dict:
        return {"system": {"test_command": ""}}


def _envelope(*children) -> str:
    calls = [child for child in children if not isinstance(child, str)]
    return ToolCalls(list(children), num_calls=str(len(calls))).reassemble()


class _RepoFixture(unittest.TestCase):
    """A throwaway repository plus a service whose project root points at it."""

    @staticmethod
    def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
        process = subprocess.run(
            [GIT, *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if process.returncode != 0:
            raise AssertionError(
                f"git {' '.join(args)} failed ({process.returncode}): {process.stderr.strip()}"
            )
        return process

    def setUp(self):
        if not GIT:
            self.skipTest("git is not available on PATH")
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "repo"
        self.root.mkdir(parents=True)
        self._git(self.root, "init", "-q")
        self._git(self.root, "symbolic-ref", "HEAD", "refs/heads/main")
        self._git(self.root, "config", "user.name", "Test")
        self._git(self.root, "config", "user.email", "test@example.com")
        self._git(self.root, "config", "commit.gpgsign", "false")

    def service(self, contents: dict[str, str] | None = None) -> ExecutorServiceImpl:
        files = StubDiskPort(contents)
        patcher = mock.patch.object(files, "get_project_root", return_value=str(self.root))
        patcher.start()
        self.addCleanup(patcher.stop)
        return ExecutorServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())

    def commit(self, rel_path: str, content: str, message: str) -> None:
        target = self.root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self._git(self.root, "add", "--", rel_path)
        self._git(self.root, "commit", "-q", "-m", message)

    def divergent(self) -> None:
        self.commit("shared.txt", "v1\n", "base")
        self._git(self.root, "checkout", "-q", "-b", "dev")
        self._git(self.root, "checkout", "-q", "main")
        self.commit("shared.txt", "v1-main\n", "main side")
        self._git(self.root, "checkout", "-q", "dev")
        self.commit("shared.txt", "v1-dev\n", "dev side")
        self._git(self.root, "checkout", "-q", "main")


class TestGitReadDispatch(_RepoFixture):

    def _run(self, service: ExecutorServiceImpl, *nodes):
        """Three values: this class reads the tree back out for shape assertions."""
        tree = ParseResult.from_text(_envelope(*nodes))
        result, err_count = service.execute(REPO_NAME, None, None, tree, 0)
        return result, err_count, tree

    def test_status_dispatch_populates_a_result(self):
        self.commit("a.txt", "one\n", "base")
        service = self.service()

        result, err_count, _ = self._run(service, GitStatus())

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 1)
        node = result.valids[0]
        self.assertTrue(node.executed)
        self.assertIsNone(node.error)
        self.assertEqual(node.git_result.current_branch, "main")

    def test_branches_dispatch_passes_through_empty_prefix(self):
        self.commit("a.txt", "one\n", "base")
        self._git(self.root, "checkout", "-q", "-b", "feature/one")
        self._git(self.root, "checkout", "-q", "main")
        service = self.service()

        result, err_count, _ = self._run(service, GitBranches(prefix=""), GitBranches(prefix="feature/"))

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 2)
        self.assertIn("feature/one", result.valids[0].git_result)
        self.assertIn("main", result.valids[0].git_result)
        self.assertEqual(result.valids[1].git_result, ("feature/one",))

    def test_diff_dispatch_honours_the_patch_attribute(self):
        self.commit("a.txt", "one\n", "base")
        self.commit("a.txt", "two\n", "change")
        service = self.service()

        base = self._git(self.root, "rev-parse", "HEAD~1").stdout.strip()
        target = self._git(self.root, "rev-parse", "HEAD").stdout.strip()

        result, err_count, _ = self._run(
            service,
            GitDiff(base=base, target=target, patch="false"),
            GitDiff(base=base, target=target, patch="true"),
        )

        self.assertEqual(err_count, 0)
        self.assertIsNone(result.valids[0].git_result.patch)
        self.assertEqual(result.valids[0].git_result.files, ("a.txt",))
        self.assertIn("two", result.valids[1].git_result.patch)

    def test_diff_dispatch_treats_an_empty_patch_value_as_false(self):
        self.commit("a.txt", "one\n", "base")
        self.commit("a.txt", "two\n", "change")
        service = self.service()

        base = self._git(self.root, "rev-parse", "HEAD~1").stdout.strip()
        target = self._git(self.root, "rev-parse", "HEAD").stdout.strip()

        result, err_count, _ = self._run(
            service, GitDiff(base=base, target=target, patch="")
        )

        self.assertEqual(err_count, 0)
        node = result.valids[0]
        self.assertIsNone(node.error, node.error)
        self.assertIsNone(node.git_result.patch)
        self.assertEqual(node.git_result.files, ("a.txt",))

    def test_diff_dispatch_rejects_an_unknown_patch_value_without_reading(self):
        service = self.service()

        with mock.patch.object(
            GitCliReader, "_run", side_effect=AssertionError("subprocess was reached")
        ):
            result, err_count, _ = self._run(
                service, GitDiff(base="main", target="dev", patch="maybe")
            )

        self.assertEqual(err_count, 0)
        node = result.valids[0]
        self.assertTrue(node.executed)
        self.assertIsNone(node.git_result)
        self.assertIn("patch", node.error)

    def test_preflight_dispatch_carries_a_hint(self):
        self.divergent()
        service = self.service()

        result, err_count, _ = self._run(
            service,
            GitCanMerge(child="dev", parent="main"),
            GitCanRebase(child="dev", parent="main"),
        )

        self.assertEqual(err_count, 0)
        merge, rebase = result.valids

        # can_apply is true on every path; the rebase prediction always declines.
        self.assertTrue(merge.git_result.can_apply)
        self.assertTrue(rebase.git_result.can_apply)
        self.assertIsNotNone(rebase.git_result.hint)
        self.assertIn("rebase", rebase.git_result.hint)

    def test_all_git_tags_dispatch_in_one_round(self):
        self.divergent()
        service = self.service()
        nodes = [
            GitStatus(),
            GitBranches(prefix=""),
            GitDiff(base="main", target="main", patch="false"),
            GitCanMerge(child="dev", parent="main"),
            GitCanRebase(child="dev", parent="main"),
        ]

        result, err_count, _ = self._run(service, *nodes)

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.valids), 5)
        for node in result.valids:
            self.assertTrue(node.executed)
            self.assertIsNone(node.error, node.error)


class TestGitReadValidation(_RepoFixture):

    def _run(self, service: ExecutorServiceImpl, *nodes):
        """Two values: execute returns tuple[CallResult, int] and nothing else."""
        tree = ParseResult.from_text(_envelope(*nodes))
        return service.execute(REPO_NAME, None, None, tree, 0)

    def test_missing_repo_is_reported_on_the_node_without_subprocess(self):
        files = StubDiskPort()
        service = ExecutorServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())

        with mock.patch.object(
            GitCliReader, "_run", side_effect=AssertionError("subprocess was reached")
        ):
            tree = ParseResult.from_text(_envelope(GitStatus()))
            result, err_count = service.execute("", None, None, tree, 0)

        self.assertEqual(err_count, 0)
        node = result.valids[0]
        self.assertTrue(node.executed)
        self.assertIsNone(node.git_result)
        self.assertIn("no repository is selected", node.error)
        self.assertFalse(node.busy)

    def test_non_directory_root_is_reported_without_subprocess(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        not_a_dir = Path(tmp.name) / "a-file.txt"
        not_a_dir.write_text("x", encoding="utf-8")

        files = StubDiskPort()
        with mock.patch.object(files, "get_project_root", return_value=str(not_a_dir)):
            service = ExecutorServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
            with mock.patch.object(
                GitCliReader, "_run", side_effect=AssertionError("subprocess was reached")
            ):
                tree = ParseResult.from_text(_envelope(GitStatus()))
                result, err_count = service.execute(REPO_NAME, None, None, tree, 0)

        self.assertEqual(err_count, 0)
        node = result.valids[0]
        self.assertIsNone(node.git_result)
        self.assertIn("not a directory", node.error)

    def test_unresolvable_root_is_reported_without_subprocess(self):
        files = StubDiskPort()
        with mock.patch.object(
            files, "get_project_root", side_effect=d.NoSuchFile("no such project")
        ):
            service = ExecutorServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
            with mock.patch.object(
                GitCliReader, "_run", side_effect=AssertionError("subprocess was reached")
            ):
                tree = ParseResult.from_text(_envelope(GitStatus()))
                result, err_count = service.execute(REPO_NAME, None, None, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertIn("could not be resolved", result.valids[0].error)

    def test_bad_ref_is_reported_on_the_node_and_does_not_fail_the_round(self):
        self.commit("a.txt", "one\n", "base")
        service = self.service()

        # The ref guard must fire before any subprocess call: patching _run to
        # raise proves it did rather than asserting on message text alone.
        with mock.patch.object(
            GitCliReader, "_run", side_effect=AssertionError("subprocess was reached")
        ):
            result, err_count = self._run(
                service, GitDiff(base="HEAD~1", target="main", patch="false")
            )

        self.assertEqual(err_count, 0)
        self.assertEqual(len(result.errors), 0)
        node = result.valids[0]
        self.assertIsNone(node.git_result)
        self.assertIsNotNone(node.error)
        self.assertIn("HEAD~1", node.error)

    def test_git_failure_is_not_a_round_error_and_does_not_clear_valids(self):
        self.commit("a.txt", "one\n", "base")
        service = self.service()

        # Two values, not three: execute has never returned a third, and this
        # helper hands back what execute produced.
        result, err_count = self._run(
            service,
            GitDiff(base="no-such-ref", target="main", patch="false"),
            GitStatus(),
        )

        self.assertEqual(err_count, 0)
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.valids), 2)
        self.assertIsNone(result.valids[0].git_result)
        self.assertIsNotNone(result.valids[0].error)
        # The healthy sibling still produced a reading.
        self.assertEqual(result.valids[1].git_result.current_branch, "main")

    def test_lock_collision_is_flagged_busy_and_not_retried(self):
        self.commit("a.txt", "one\n", "base")
        service = self.service()

        calls: list[list] = []

        def busy(args, allow_fail: bool = False):
            calls.append(list(args))
            raise d.GitOpsError(
                "fatal: Unable to create '/repo/.git/index.lock': File exists."
            )

        with mock.patch.object(GitCliReader, "_run", side_effect=busy):
            result, err_count = self._run(service, GitStatus())

        self.assertEqual(err_count, 0)
        node = result.valids[0]
        self.assertTrue(node.busy)
        self.assertIn("index.lock", node.error)
        # Exactly one attempt: a retry would need the write side's lock discipline,
        # which this item does not own.
        self.assertEqual(len(calls), 1)

    def test_gitops_error_hint_is_preserved_on_the_node(self):
        self.commit("a.txt", "one\n", "base")
        service = self.service()

        with mock.patch.object(
            GitCliReader,
            "_run",
            side_effect=d.GitOpsError("git failed", hint="try again after a fetch"),
        ):
            result, err_count = self._run(service, GitStatus())

        self.assertEqual(err_count, 0)
        self.assertEqual(result.valids[0].hint, "try again after a fetch")


class TestGitReadsAgainstRoundInvariants(unittest.TestCase):

    def _service(self) -> ExecutorServiceImpl:
        files = StubDiskPort()
        patcher = mock.patch.object(files, "get_project_root", return_value="/repos/repo")
        patcher.start()
        self.addCleanup(patcher.stop)
        return ExecutorServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())

    def test_structural_error_still_discards_git_reads(self):
        service = self._service()
        # A doc_edit with no domain/prompt context cannot be resolved, so
        # _resolve_document_edit appends a real error and errs is non-empty. Two
        # duplicate Create calls would not do it: nothing is written before
        # validation, so both fingerprint None and both are accepted.
        tree = ParseResult.from_text(_envelope(
            DocEdit(["edit body"], doc_name="spec.md"),
            GitStatus(),
        ))

        result, err_count = service.execute(REPO_NAME, None, None, tree, 0)

        self.assertEqual(err_count, 1)
        self.assertEqual(result.valids, [])
        self.assertEqual(len(result.errors), 1)

    def test_git_only_round_with_no_repo_is_still_a_valid_round(self):
        files = StubDiskPort()
        service = ExecutorServiceImpl(files=files, cfg_ingestor=StubConfigParserPort())
        tree = ParseResult.from_text(_envelope(GitStatus()))

        result, err_count = service.execute("", None, None, tree, 0)

        # The node executed and reported why it could not read; the round itself was
        # well formed, so error_count must not move.
        self.assertEqual(err_count, 0)
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.valids), 1)
        self.assertIsNotNone(result.valids[0].error)

    def test_non_repository_root_produces_a_node_error_not_a_crash(self):
        service = self._service()
        tree = ParseResult.from_text(_envelope(GitStatus()))

        result, err_count = service.execute(REPO_NAME, None, None, tree, 0)

        self.assertEqual(err_count, 0)
        self.assertEqual(result.errors, [])
        self.assertIsNone(result.valids[0].git_result)
        self.assertIsNotNone(result.valids[0].error)


if __name__ == "__main__":
    unittest.main()