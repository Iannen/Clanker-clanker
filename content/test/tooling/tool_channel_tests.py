import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.adapters import LinuxDiskAdapter
from backend.core.engine_deps import DiffReport, GitOpsError, PreflightReport, RepoStatus
from backend.tooling import MCPClient, tool_registry

import mcp_hello

from stubs import SIMPLE_TOOL, _FakeAdapter, _FakeReader, _StubChannel


class _StubbedReader(unittest.TestCase):
    roots: list[object] = []

    def setUp(self):
        _StubbedReader.roots = []
        self.roots = _StubbedReader.roots
        outer = self

        class _RecordingReader(_FakeReader):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                outer.roots.append(self.root)

        patcher = mock.patch.object(mcp_hello, "GitCliReader", _RecordingReader)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())
        mcp_hello.bind_disk_adapter(_FakeAdapter())


class TestGitTools(_StubbedReader):

    def test_an_unknown_repository_is_refused_by_name_and_the_known_ones_listed(self):
        result = mcp_hello.git_status("no_such_repo")
        self.assertIn("no_such_repo", result)
        self.assertIn("alpha", result)
        self.assertIn("beta", result)
        self.assertEqual(self.roots, [])

    def test_an_empty_repository_name_is_refused_by_name(self):
        self.assertIn("repo_name", mcp_hello.git_status(""))
        self.assertIn("repo_name", mcp_hello.git_diff("  ", "main", "dev"))

    def test_no_bound_adapter_refuses_rather_than_falling_back(self):
        mcp_hello.bind_disk_adapter(None)
        result = mcp_hello.git_status("alpha")
        self.assertIn("no disk adapter", result)

    def test_the_reader_is_constructed_from_the_resolved_project_root(self):
        mcp_hello.git_status("alpha")
        self.assertEqual(len(self.roots), 1)

    def test_git_status_reports_the_checkout_and_says_no_ref_selects_it(self):
        result = mcp_hello.git_status("alpha")
        self.assertIn("branch: dev", result)
        self.assertIn("dirty: yes", result)
        self.assertIn("dev_ahead: 2", result)
        self.assertIn("dev_behind: 1", result)
        self.assertIn("changed_files: a.txt, b.txt", result)
        self.assertIn("untracked_files: c.txt", result)
        self.assertIn("no ref argument selects it", result)
        self.assertIn("</git_status>", result)

    def test_git_diff_echoes_the_refs_the_caller_supplied(self):
        result = mcp_hello.git_diff("alpha", "main", "dev")
        self.assertIn("base: main", result)
        self.assertIn("target: dev", result)
        self.assertIn("not requested", result)
        self.assertNotIn("line one", result)

    def test_git_diff_returns_the_patch_body_when_asked(self):
        result = mcp_hello.git_diff("alpha", "main", "dev", patch=True)
        self.assertIn("line one", result)
        self.assertIn("line two", result)
        self.assertNotIn("not requested", result)

    def test_a_patch_over_the_line_cap_is_stated_as_truncated(self):
        long_patch = "\n".join(f"line {index}" for index in range(1, 501))

        class _Patching(_FakeReader):
            def diff(self, base, target, include_patch=False):
                return DiffReport(
                    base=base, target=target, files=("a.txt",), patch=long_patch
                )

        with mock.patch.object(mcp_hello, "GitCliReader", _Patching):
            result = mcp_hello.git_diff(
                "alpha", "main", "dev", patch=True
            )

        shown = result.split("patch:\n", 1)[1]
        lines = shown.splitlines()
        self.assertEqual(lines[0], "line 1")
        self.assertIn(f"line {mcp_hello.MAX_PATCH_LINES}", lines)
        self.assertIn("patch truncated", result)
        self.assertIn(str(500 - mcp_hello.MAX_PATCH_LINES), result)
        self.assertIn("of 500 lines omitted", result)

    def test_a_list_of_paths_over_the_cap_is_stated_as_truncated(self):
        many = tuple(f"file_{index}.txt" for index in range(80))

        class _Listing(_FakeReader):
            def diff(self, base, target, include_patch=False):
                return DiffReport(base=base, target=target, files=many)

        with mock.patch.object(mcp_hello, "GitCliReader", _Listing):
            result = mcp_hello.git_diff("alpha", "main", "dev")

        self.assertIn("… and 20 more", result)
        self.assertEqual(mcp_hello.MAX_LISTED_FILES, 60)

    def test_git_branches_passes_the_prefix_as_a_filter(self):
        seen: list[tuple] = []

        class _Recording(_FakeReader):
            def list_branches(self, prefix=None):
                seen.append(prefix)
                return super().list_branches(prefix)

        with mock.patch.object(mcp_hello, "GitCliReader", _Recording):
            mcp_hello.git_branches("alpha", prefix="dev")
            mcp_hello.git_branches("alpha")

        self.assertEqual(seen, ["dev", None])

    def test_a_git_error_reaches_the_model_as_a_string_naming_the_repository(self):
        class _Refusing(_FakeReader):
            def status(self):
                raise GitOpsError(f"'{self.root}' is not a git repository")

        with mock.patch.object(mcp_hello, "GitCliReader", _Refusing):
            result = mcp_hello.git_status("alpha")

        self.assertIsInstance(result, str)
        self.assertIn("not a git repository", result)
        self.assertIn("alpha", result)

    def test_a_hint_on_a_refusal_is_not_dropped(self):
        class _Hinting(_FakeReader):
            def can_merge(self, child, parent):
                raise GitOpsError(
                    "ref 'feature' does not resolve to a commit",
                    hint="the ref may not exist in this repository",
                )

        with mock.patch.object(mcp_hello, "GitCliReader", _Hinting):
            result = mcp_hello.git_can_merge("alpha", "feature", "main")

        self.assertIn("does not resolve", result)
        self.assertIn("the ref may not exist in this repository", result)

    def test_can_rebase_surfaces_its_decline_on_every_call(self):
        result = mcp_hello.git_can_rebase("alpha", "dev", "main")

        self.assertIn("rebase conflict prediction was not attempted", result)
        self.assertIn("applies nothing", result)
        self.assertIn("recommendation, not a guarantee", result)
        self.assertIn("</git_can_rebase>", result)

    def test_an_empty_conflicting_list_beside_a_hint_is_never_clean(self):
        class _Unsimulated(_FakeReader):
            def can_merge(self, child, parent):
                return PreflightReport(
                    can_apply=True,
                    overlapping_files=("a.txt",),
                    hint="conflicts were not simulated",
                )

        with mock.patch.object(mcp_hello, "GitCliReader", _Unsimulated):
            result = mcp_hello.git_can_merge("alpha", "dev", "main")

        self.assertIn("not determined", result)
        self.assertIn("not a clean result", result)
        self.assertIn("conflicts were not simulated", result)
        self.assertNotIn("conflicting_files: (none predicted", result)

    def test_a_predicted_conflict_is_listed_rather_than_dismissed(self):
        result = mcp_hello.git_can_merge("alpha", "dev", "main")
        self.assertIn("conflicting_files: a.txt", result)
        self.assertIn("overlapping_files: a.txt", result)

    def test_a_missing_ref_argument_is_refused_by_name(self):
        self.assertIn("child", mcp_hello.git_can_merge("alpha", "", "main"))
        self.assertIn("parent", mcp_hello.git_can_merge("alpha", "dev", "  "))
        self.assertIn("target", mcp_hello.git_diff("alpha", "main", ""))
        self.assertIn("base", mcp_hello.git_diff("alpha", "", "dev"))

    def test_a_non_boolean_patch_is_refused_rather_than_truthed(self):
        self.assertIn("boolean", mcp_hello.git_diff("alpha", "main", "dev", patch="yes"))

    def test_the_five_readers_reach_the_model_through_the_client(self):
        handle = mcp_hello.build_channel_handle(_FakeAdapter())
        client = MCPClient(handle.channel)
        result = client.call(tool_registry.GIT_STATUS, {"repo_name": "alpha"})
        self.assertTrue(result.ok)
        self.assertIn("branch: dev", result.as_tool_content())

    def test_a_refusal_is_not_an_exception_so_the_turn_continues(self):
        client = MCPClient(
            mcp_hello.InProcessChannel(mcp_hello.build_dispatch(_FakeAdapter()))
        )
        result = client.call(tool_registry.GIT_STATUS, {"repo_name": "nope"})
        self.assertTrue(result.ok)
        self.assertIn("nope", result.as_tool_content())


class TestRepoList(_StubbedReader):

    def test_every_project_is_listed_with_its_branch(self):
        result = mcp_hello.get_repos()
        self.assertIn("alpha", result)
        self.assertIn("beta", result)
        self.assertIn("branch: dev", result)
        self.assertIn("<get_repos>", result)

    def test_a_directory_that_is_not_a_repository_is_reported_not_refused(self):
        class _NotAGitRepo(_FakeReader):
            def status(self):
                raise GitOpsError(f"'{self.root}' is not a git repository")

        with mock.patch.object(mcp_hello, "GitCliReader", _NotAGitRepo):
            result = mcp_hello.get_repos()

        self.assertIn("alpha", result)
        self.assertIn("beta", result)
        self.assertIn("not a git repository", result)

    def test_a_repository_whose_root_cannot_be_resolved_does_not_fail_the_list(self):
        class _BrokenAdapter(_FakeAdapter):
            def get_project_root(self, repo_name: str) -> str:
                if repo_name == "beta":
                    raise OSError("no such directory")
                return f"/tmp/{repo_name}"

        mcp_hello.bind_disk_adapter(_BrokenAdapter())
        result = mcp_hello.get_repos()
        self.assertIn("alpha", result)
        self.assertIn("could not be resolved", result)

    def test_a_detached_head_is_stated_rather_than_blank(self):
        class _Detached(_FakeReader):
            def status(self):
                return RepoStatus(
                    current_branch=None,
                    is_dirty=False,
                    has_main=True,
                    has_dev=False,
                    main_sha="a" * 40,
                    dev_sha=None,
                    dev_ahead=0,
                    dev_behind=0,
                )

        with mock.patch.object(mcp_hello, "GitCliReader", _Detached):
            result = mcp_hello.get_repos()
        self.assertIn("(detached head)", result)

    def test_an_empty_projects_root_is_a_stated_empty_list(self):
        class _EmptyAdapter:
            def get_project_directories(self) -> list[str]:
                return []

        mcp_hello.bind_disk_adapter(_EmptyAdapter())
        result = mcp_hello.get_repos()
        self.assertIn("(none)", result)

    def test_no_bound_adapter_is_a_refusal_not_an_empty_list(self):
        mcp_hello.bind_disk_adapter(None)
        result = mcp_hello.get_repos()
        self.assertIn("no disk adapter", result)


class TestShowTool(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.projects_root = root / "projects"
        self.asset_root = root / "assets"
        (self.projects_root / "alpha" / "notes").mkdir(parents=True)
        (self.projects_root / "beta").mkdir(parents=True)
        self.asset_root.mkdir(parents=True)

        (self.projects_root / "alpha" / "notes" / "plan.md").write_text(
            "the plan", encoding="utf-8"
        )
        (self.projects_root / "beta" / "only.txt").write_text("beta only", encoding="utf-8")
        (self.projects_root / "outside.txt").write_text("outside", encoding="utf-8")
        self.outside = self.projects_root / "outside.txt"

        self.adapter = LinuxDiskAdapter(
            asset_root=self.asset_root, projects_root=self.projects_root
        )
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())
        self.addCleanup(self._tmp.cleanup)
        mcp_hello.bind_disk_adapter(self.adapter)

    def test_a_valid_repository_and_path_return_that_files_content(self):
        result = mcp_hello.show("alpha", "notes/plan.md")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["repo_name"], "alpha")
        self.assertEqual(result["path"], "notes/plan.md")
        self.assertEqual(result["content"], "the plan")

    def test_a_repository_outside_the_project_list_is_refused_and_named(self):
        result = mcp_hello.show("no_such_repo", "notes/plan.md")
        self.assertEqual(result["status"], "error")
        self.assertIn("no_such_repo", result["error"])
        self.assertIn("alpha", result["error"])
        self.assertIn("beta", result["error"])

    def test_a_path_escaping_the_projects_root_is_refused(self):
        result = mcp_hello.show("alpha", "../outside.txt")
        self.assertEqual(result["status"], "error")
        self.assertIn("..", result["error"])
        self.assertNotIn("content", result)

    def test_resolution_never_happens_for_an_escaping_path(self):
        with mock.patch.object(Path, "read_text") as read_text:
            result = mcp_hello.show("alpha", "../outside.txt")

        self.assertEqual(result["status"], "error")
        read_text.assert_not_called()
        self.assertTrue(self.outside.is_file())

    def test_an_absolute_path_is_refused_rather_than_joined(self):
        result = mcp_hello.show("alpha", str(self.outside))
        self.assertEqual(result["status"], "error")
        self.assertIn("project-relative", result["error"])

    def test_a_missing_file_is_a_stated_failure_rather_than_a_raise(self):
        result = mcp_hello.show("alpha", "notes/absent.md")
        self.assertEqual(result["status"], "error")
        self.assertIn("notes/absent.md", result["error"])

    def test_a_directory_is_a_stated_failure_not_a_raise(self):
        result = mcp_hello.show("alpha", "notes")
        self.assertEqual(result["status"], "error")
        self.assertIn("directory", result["error"])

    def test_empty_arguments_are_refused_by_name(self):
        self.assertIn("repo_name", mcp_hello.show("", "notes/plan.md")["error"])
        self.assertIn("path", mcp_hello.show("alpha", "")["error"])

    def test_no_bound_adapter_refuses_rather_than_falling_back(self):
        mcp_hello.bind_disk_adapter(None)
        result = mcp_hello.show("alpha", "notes/plan.md")
        self.assertEqual(result["status"], "error")
        self.assertIn("no disk adapter", result["error"])

    def test_show_reaches_the_model_through_the_client(self):
        handle = mcp_hello.build_channel_handle(self.adapter)
        client = MCPClient(handle.channel)
        result = client.call("show", {"repo_name": "beta", "path": "only.txt"})
        self.assertTrue(result.ok)
        self.assertEqual(result.payload["content"], "beta only")

    def test_a_refusal_is_not_an_exception_so_the_turn_continues(self):
        client = MCPClient(
            mcp_hello.InProcessChannel(mcp_hello.build_dispatch(self.adapter))
        )
        result = client.call("show", {"repo_name": "alpha", "path": "../outside.txt"})
        self.assertTrue(result.ok)
        self.assertEqual(result.payload["status"], "error")

    def test_get_repos_over_the_real_tree_lists_the_real_repositories(self):
        result = mcp_hello.get_repos()
        self.assertIn("alpha", result)
        self.assertIn("beta", result)


class TestChannelOnlyHandle(unittest.TestCase):

    def tearDown(self):
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())

    def test_the_channel_runs_the_tool_with_no_server_and_no_transport(self):
        handle = mcp_hello.build_channel_handle(_FakeAdapter())

        self.assertIsNone(handle.server)
        self.assertIsNone(handle.uvicorn_server)
        self.assertIsNone(handle.thread)
        self.assertFalse(handle.running)
        self.assertFalse(handle.has_endpoint)
        self.assertIsNone(handle.url)

        with mock.patch.object(mcp_hello, "GitCliReader", _FakeReader):
            result = MCPClient(handle.channel).call(
                tool_registry.GIT_STATUS, {"repo_name": "alpha"}
            )
        self.assertTrue(result.ok)
        self.assertIn("branch: dev", result.as_tool_content())

    def test_a_handle_built_without_an_adapter_carries_no_tool(self):
        mcp_hello.bind_disk_adapter(None)
        handle = mcp_hello.build_channel_handle()
        self.assertFalse(handle.has_endpoint)
        self.assertRaises(KeyError, handle.channel.call_tool, tool_registry.SHOW, {})

    def test_stop_and_running_are_safe_with_nothing_to_stop(self):
        handle = mcp_hello.build_channel_handle(_FakeAdapter())
        handle.stop()
        handle.stop()
        self.assertFalse(handle.running)


class TestClientFailureShapes(unittest.TestCase):

    def tearDown(self):
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())

    def test_a_client_with_no_channel_reports_a_failure_instead_of_raising(self):
        result = MCPClient(None).call(SIMPLE_TOOL, {})
        self.assertFalse(result.ok)
        self.assertIn("no MCP server handle", result.error)

    def test_an_undeclared_tool_is_refused_by_the_client(self):
        result = MCPClient(_StubChannel()).call("hello_world", {})
        self.assertFalse(result.ok)
        self.assertIn("hello_world", result.error)

    def test_an_unknown_tool_name_yields_a_failed_result_rather_than_raising(self):
        mcp_hello.bind_disk_adapter(_FakeAdapter())
        handle = mcp_hello.build_channel_handle()
        self.assertRaises(KeyError, handle.channel.call_tool, "no_such_tool", {})

        result = MCPClient(handle.channel).call("no_such_tool", {})
        self.assertFalse(result.ok)
        self.assertIn("no_such_tool", result.error)
        self.assertIn("failed", result.as_tool_content())


if __name__ == "__main__":
    unittest.main()