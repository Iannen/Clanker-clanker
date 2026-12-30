import importlib
import inspect
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backend.adapters import LinuxDiskAdapter
from backend.core import entities as e
from backend.core.engine_deps import DiffReport, GitOpsError, PreflightReport, RepoStatus
from backend.tooling import MCPClient, request_context, tool_registry

import mcp_hello

from stubs import SIMPLE_TOOL, _FakeAdapter, _FakeReader, _StubChannel

PROJECTS_TOKEN = f"{e.PathTokens.PROJECTS}"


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


class _TreeBound(unittest.TestCase):
    """A real directory tree bound as one project, for the tools that read the tree."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())
        self.bind_root(self.root)

    def bind_root(self, root: Path) -> None:
        class _Adapter:
            def get_project_directories(self) -> list[str]:
                return ["alpha"]

            def get_project_root(self, repo_name: str) -> str:
                return str(root)

        mcp_hello.bind_disk_adapter(_Adapter())

    def write(self, relative: str, text: str = "content\n") -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target


class TestRepoManifest(_TreeBound):
    """``repo_manifest``: one level of children, never a recursive flat list."""

    def test_a_scoped_path_lists_its_children_one_level_deep(self):
        self.write("src/pkg/main.py", "print(1)\n")
        self.write("src/pkg/util.py", "pass\n")
        self.write("src/README.md", "# src\n")

        result = mcp_hello.repo_manifest("alpha", "src")

        self.assertIn("scope: src", result)
        self.assertIn("  pkg (2 files)", result)
        self.assertIn("  README.md", result)
        self.assertNotIn("src/pkg/main.py", result)
        self.assertNotIn("src/pkg/util.py", result)

    def test_a_directory_entry_carries_a_recursive_count(self):
        self.write("src/deep/one.py", "pass\n")
        self.write("src/deep/two.py", "pass\n")
        self.write("src/deep/three.py", "pass\n")

        result = mcp_hello.repo_manifest("alpha", "src")

        self.assertIn("  deep (3 files)", result)
        self.assertIn("recursively", result)
        self.assertIn("one level only", result)

    def test_an_empty_directory_and_a_filtered_one_render_the_same_listing(self):
        """No exclusion is applied, so a listing with nothing beneath it is
        simply empty and asserts no cause it cannot know.
        """
        (self.root / "empty").mkdir()
        self.write(".git/config", "[core]\n")

        result = mcp_hello.repo_manifest("alpha", "empty")

        self.assertIn("directories:\n  (none)", result)
        self.assertIn("files:\n  (none)", result)

    def test_nothing_is_filtered_from_the_listing(self):
        self.write(".git/config", "[core]\n")
        self.write("node_modules/pkg/index.js", "module.exports = {}\n")
        self.write("__pycache__/mod.cpython-312.pyc", "bytecode\n")

        result = mcp_hello.repo_manifest("alpha")

        self.assertIn("  .git (1 files)", result)
        self.assertIn("  node_modules (1 files)", result)
        self.assertIn("  __pycache__ (1 files)", result)
        self.assertNotIn("excluded", result)

    def test_the_repository_alone_names_the_root_children(self):
        self.write("src/main.py", "print(1)\n")
        self.write("src/util.py", "pass\n")
        self.write("README.md", "# alpha\n")

        result = mcp_hello.repo_manifest("alpha")

        self.assertIn("scope: repository root", result)
        self.assertIn("  src (2 files)", result)
        self.assertIn("  README.md", result)
        self.assertNotIn("src/main.py", result)

    def test_a_path_that_names_a_file_reports_existence_and_size(self):
        self.write("README.md", "# alpha\n")

        result = mcp_hello.repo_manifest("alpha", "README.md")

        self.assertIn("path: README.md", result)
        self.assertIn("exists: yes", result)
        self.assertIn(f"size_bytes: {(self.root / 'README.md').stat().st_size}", result)

    def test_a_path_that_does_not_exist_is_refused_by_name(self):
        result = mcp_hello.repo_manifest("alpha", "nope")

        self.assertIn("does not exist", result)
        self.assertIn("nope", result)

    def test_an_escaping_path_is_refused_and_never_walked(self):
        with mock.patch.object(Path, "rglob") as rglob, mock.patch.object(
            Path, "iterdir"
        ) as iterdir:
            result = mcp_hello.repo_manifest("alpha", "../outside")

        self.assertIn("..", result)
        self.assertIn("repo_name: alpha", result)
        rglob.assert_not_called()
        iterdir.assert_not_called()

    def test_an_absolute_path_is_refused_rather_than_joined(self):
        with mock.patch.object(Path, "iterdir") as iterdir:
            result = mcp_hello.repo_manifest("alpha", str(self.root))

        self.assertIn("project-relative", result)
        iterdir.assert_not_called()

    def test_a_non_string_path_is_refused_rather_than_ignored(self):
        result = mcp_hello.repo_manifest("alpha", 7)

        self.assertIn("path is optional", result)

    def test_an_unknown_repository_is_refused_and_the_known_ones_listed(self):
        result = mcp_hello.repo_manifest("no_such_repo")

        self.assertIn("no_such_repo", result)
        self.assertIn("alpha", result)

    def test_no_bound_adapter_refuses_rather_than_falling_back(self):
        mcp_hello.bind_disk_adapter(None)

        self.assertIn("no disk adapter", mcp_hello.repo_manifest("alpha"))

    def test_the_file_listing_is_capped_and_the_cap_is_stated(self):
        """Zero-padded names, so the listing order is the numeric order.

        Unpadded names sort lexicographically, which puts ``file_7`` and
        ``file_70`` after ``file_69`` and makes the 60th listed entry ``file_63``.
        The cap was then exercised correctly while the assertion about the first
        omitted entry named one that is inside the cap.
        """
        for index in range(1, mcp_hello.MAX_LISTED_FILES + 11):
            self.write(f"src/file_{index:03d}.txt")

        result = mcp_hello.repo_manifest("alpha", "src")
        listed = [
            line.strip()
            for line in result.splitlines()
            if line.startswith("  file_")
        ]

        self.assertEqual(len(listed), mcp_hello.MAX_LISTED_FILES)
        self.assertIn("  file_001.txt", result)
        self.assertIn("  file_060.txt", result)
        self.assertIn("… and 10 more", result)
        self.assertNotIn("file_061.txt", result)
        self.assertNotIn("file_070.txt", result)

    def test_the_directory_listing_is_capped_and_the_cap_is_stated(self):
        for index in range(1, mcp_hello.MAX_LISTED_DIRECTORIES + 11):
            self.write(f"many/dir_{index:03d}/f.txt")

        result = mcp_hello.repo_manifest("alpha", "many")
        listed = [
            line.strip()
            for line in result.splitlines()
            if line.startswith("  dir_")
        ]

        self.assertEqual(len(listed), mcp_hello.MAX_LISTED_DIRECTORIES)
        self.assertIn(f"… and 10 more", result)

    def test_an_absolute_host_path_is_never_echoed_into_the_listing(self):
        self.write("src/main.py", "print(1)\n")

        result = mcp_hello.repo_manifest("alpha", "src")

        self.assertNotIn(str(self.root), result)

    def test_the_listing_reaches_the_model_through_the_client(self):
        self.write("src/main.py", "print(1)\n")

        client = MCPClient(mcp_hello.InProcessChannel(mcp_hello.build_dispatch()))
        result = client.call(tool_registry.REPO_MANIFEST, {"repo_name": "alpha"})

        self.assertTrue(result.ok)
        self.assertIn("  src (1 files)", result.as_tool_content())


class TestRunTests(_TreeBound):
    """``run_tests``: the command is operator configuration, never an argument."""

    CONFIG = ".clanker/pud_config.yaml"

    def write_config(self, raw: str = "", raw_bytes: bytes | None = None) -> None:
        target = self.root / self.CONFIG
        target.parent.mkdir(parents=True, exist_ok=True)
        if raw_bytes is not None:
            target.write_bytes(raw_bytes)
        else:
            target.write_text(raw, encoding="utf-8")

    def bind_parser(self, result: dict, error: str | None = None) -> None:
        """Swap ``RuamelYamlParserAdapter`` on the real module.

        The parser is reached only once a readable configuration file is on disk,
        so binding a stub alone does not put it under test — see ``configure``.

        ``result`` is what ``get_as_dict`` returns, or ``error`` is what it raises.
        """

        class _StubParser:
            def get_as_dict(self, raw_text: str) -> dict:
                if error is not None:
                    raise RuntimeError(error)
                return result

        module = importlib.import_module("backend.adapters.yaml_parser")
        patcher = mock.patch.object(module, "RuamelYamlParserAdapter", _StubParser)
        patcher.start()
        self.addCleanup(patcher.stop)

    def configure(self, data: dict) -> None:
        """Put a readable config on disk, then bind a parser that returns ``data``.

        Both halves are needed. ``_read_test_command`` reads the file before it
        calls the parser, so a stub without a file on disk is never reached and
        the call reports a missing configuration instead.

        ``data`` must be a mapping carrying a ``system`` section: a stub returning
        ``{}`` reads as "declares no 'system' section", which is a different
        reading from a declared section that configures no command.
        """
        self.write_config("system:\n  repository: alpha\n")
        self.bind_parser(data)

    def command(self, body: str) -> str:
        return f'"{sys.executable}" -c "{body}"'

    def test_the_configured_command_runs_and_reports_its_exit_code_and_output(self):
        self.configure({"system": {"test_command": self.command("print('out line')")}})

        result = mcp_hello.run_tests("alpha")

        self.assertIn("exit_code: 0", result)
        self.assertIn("out line", result)
        self.assertIn("<run_tests>", result)
        self.assertIn("</run_tests>", result)
        self.assertNotIn("not run:", result)

    def test_a_nonzero_exit_code_is_reported_rather_than_refused(self):
        self.configure({"system": {"test_command": self.command("import sys; sys.exit(3)")}})

        result = mcp_hello.run_tests("alpha")

        self.assertIn("exit_code: 3", result)
        self.assertNotIn("could not be run", result)

    def test_stderr_is_reported_beside_stdout(self):
        self.configure(
            {
                "system": {
                    "test_command": self.command(
                        "import sys; print('out line'); "
                        "sys.stderr.write('warn line\\n')"
                    )
                }
            }
        )

        result = mcp_hello.run_tests("alpha")

        self.assertIn("out line", result)
        self.assertIn("warn line", result)

    def test_a_command_producing_nothing_says_so(self):
        self.configure({"system": {"test_command": self.command("pass")}})

        result = mcp_hello.run_tests("alpha")

        self.assertIn("exit_code: 0", result)
        self.assertIn("the command produced nothing on stdout or stderr", result)

    def test_the_timeout_is_reported_as_a_timeout_and_says_nothing_about_output(self):
        self.configure(
            {
                "system": {
                    "test_command": self.command("import time; time.sleep(30)")
                }
            }
        )

        with mock.patch.object(mcp_hello, "TEST_TIMEOUT_SECONDS", 1):
            result = mcp_hello.run_tests("alpha")

        self.assertIn("timed out after 1 seconds", result)
        self.assertIn("command:", result)
        self.assertNotIn("output:", result)
        self.assertNotIn("exit_code:", result)
        self.assertNotIn("could not be run", result)

    def test_the_timeout_branch_precedes_the_generic_one(self):
        """Reordering turns a timeout into a generic failure without any test moving.

        ``TimeoutExpired`` is a ``SubprocessError``, and the generic ``except
        Exception`` sits below it, so the order of the two arms is the only thing
        that makes a timeout legible.
        """
        source = inspect.getsource(mcp_hello.run_tests)

        self.assertTrue(issubclass(subprocess.TimeoutExpired, subprocess.SubprocessError))
        self.assertLess(
            source.index("except subprocess.TimeoutExpired"),
            source.index("except Exception"),
        )

    def test_no_command_configured_is_a_reading_not_a_refusal(self):
        self.configure({"system": {"repository": "alpha"}})

        result = mcp_hello.run_tests("alpha")

        self.assertIsInstance(result, str)
        self.assertIn("not run:", result)
        self.assertIn("configures no 'system.test_command'", result)
        self.assertNotIn("could not be run", result)

    def test_an_empty_mapping_reads_as_declaring_no_system_section(self):
        """Why ``configure`` above must return a mapping and not ``{}``."""
        self.write_config("system:\n  test_command: never read\n")
        self.bind_parser({})

        result = mcp_hello.run_tests("alpha")

        self.assertIn("declares no 'system' section", result)
        self.assertNotIn("configures no 'system.test_command'", result)

    def test_a_system_section_that_is_not_a_mapping_is_a_reading(self):
        self.configure({"system": "alpha"})

        self.assertIn("declares no 'system' section", mcp_hello.run_tests("alpha"))

    def test_a_missing_configuration_file_is_a_reading_naming_the_path(self):
        result = mcp_hello.run_tests("alpha")

        self.assertIn("no configuration file", result)
        self.assertIn(self.CONFIG, result)

    def test_a_non_utf8_configuration_states_a_reading_rather_than_raising(self):
        self.write_config(raw_bytes=b"\xff\xfe\x00\x01system:\n")

        result = mcp_hello.run_tests("alpha")

        self.assertIn("is not valid UTF-8 text", result)
        self.assertIn("not run:", result)

    def test_an_unparsable_configuration_states_a_reading_rather_than_raising(self):
        self.write_config("system:\n  test_command: [\n")
        self.bind_parser({}, error="broken config")

        result = mcp_hello.run_tests("alpha")

        self.assertIn("exists but could not be parsed", result)
        self.assertIn("broken config", result)
        self.assertIn("not run:", result)

    def test_no_absolute_path_is_echoed_into_the_output(self):
        """The directory the command ran in is a host fact, not a model input."""
        self.configure({"system": {"test_command": self.command("print('ok')")}})

        result = mcp_hello.run_tests("alpha")

        self.assertIn("exit_code: 0", result)
        self.assertNotIn(str(self.root), result)
        self.assertNotIn("cwd:", result)

    def test_an_unknown_repository_is_refused_before_anything_is_read(self):
        """Resolution refuses first, so the configuration is never opened."""
        read = mock.patch.object(Path, "read_text", side_effect=AssertionError)
        read.start()
        self.addCleanup(read.stop)
        self.configure({"system": {"test_command": self.command("print('ok')")}})

        result = mcp_hello.run_tests("no_such_repo")

        self.assertIn("no_such_repo", result)
        self.assertIn("repo_name: no_such_repo", result)

    def test_an_empty_repository_name_is_refused_by_name(self):
        self.assertIn("repo_name", mcp_hello.run_tests(""))

    def test_no_bound_adapter_refuses_rather_than_falling_back(self):
        mcp_hello.bind_disk_adapter(None)

        self.assertIn("no disk adapter", mcp_hello.run_tests("alpha"))

    def test_the_run_reaches_the_model_through_the_client(self):
        self.configure({"system": {"test_command": self.command("print('ok')")}})

        client = MCPClient(mcp_hello.InProcessChannel(mcp_hello.build_dispatch()))
        result = client.call(tool_registry.RUN_TESTS, {"repo_name": "alpha"})

        self.assertTrue(result.ok)
        self.assertIn("exit_code: 0", result.as_tool_content())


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


class _WriteAdapter:
    """A token-keyed file store that also answers the scope walk.

    ``get_dir_manifest`` is asked for the agent home and answers with
    repo-first paths and no token, which is the shape the real adapter returns
    for the projects root; the read and write methods take the tokenized path
    the writes build. Both shapes are therefore present in one stub.
    """

    def __init__(self, files: dict[str, str]):
        self.files = dict(files)

    def get_project_directories(self) -> list[str]:
        return ["alpha", "beta"]

    def get_project_root(self, repo_name: str) -> str:
        return f"/tmp/{repo_name}"

    def get_dir_manifest(self, basepath_token, rel_roots=None) -> set[str]:
        prefix = f"{PROJECTS_TOKEN}/"
        return {
            path[len(prefix):] if path.startswith(prefix) else path
            for path in self.files
        }

    def get_file_contents(self, tokenized_path: str) -> str:
        if tokenized_path in self.files:
            return self.files[tokenized_path]
        raise FileNotFoundError(tokenized_path)

    def write_file(self, tokenized_path: str, content: str) -> None:
        self.files[tokenized_path] = content

    def delete_file(self, tokenized_path: str) -> None:
        del self.files[tokenized_path]


class TestWriteGrounding(unittest.TestCase):
    """create, update and delete ground on the agent fileset rather than on the
    render, so the agent that may read a path is the one that may write it.
    """

    def setUp(self):
        self.main_path = f"{PROJECTS_TOKEN}/alpha/content/main.py"
        self.new_path = f"{PROJECTS_TOKEN}/alpha/content/new.py"

        self.adapter = _WriteAdapter(
            {
                self.main_path: "old\n",
                f"{PROJECTS_TOKEN}/alpha/README.md": "# alpha\n",
                f"{PROJECTS_TOKEN}/beta/lib.py": "beta\n",
            }
        )
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())
        mcp_hello.bind_disk_adapter(self.adapter)

        self.agent = self._agent()
        token = request_context.publish({"agent": self.agent})
        self.addCleanup(request_context.reset, token)

    def _fileset(self, includes, excludes=None):
        return SimpleNamespace(
            includes=[SimpleNamespace(value=value) for value in includes],
            excludes=[SimpleNamespace(value=value) for value in (excludes or [])],
        )

    def _agent(self, fileset=None):
        return SimpleNamespace(
            name="writer",
            home=PROJECTS_TOKEN,
            fileset=(
                self._fileset(["alpha/content"]) if fileset is None else fileset
            ),
            tools=None,
        )

    def _client(self, agent=None) -> MCPClient:
        return MCPClient(
            mcp_hello.InProcessChannel(mcp_hello.build_dispatch(self.adapter)),
            agent=self.agent if agent is None else agent,
            adapter=self.adapter,
        )

    def _unbound(self):
        return mock.patch.object(request_context, "current", return_value=None)

    def test_a_path_inside_the_fileset_writes(self):
        result = mcp_hello.update("alpha", "content/main.py", "new\n")

        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.adapter.files[self.main_path], "new\n")

    def test_a_delete_inside_the_fileset_removes_the_file(self):
        result = mcp_hello.delete("alpha", "content/main.py")

        self.assertEqual(result["status"], "ok")
        self.assertNotIn(self.main_path, self.adapter.files)

    def test_a_create_accepts_a_path_that_does_not_exist(self):
        result = mcp_hello.create("alpha", "content/new.py", "x = 1\n")

        self.assertEqual(result["status"], "ok")
        self.assertIn("created", result["message"])
        self.assertEqual(self.adapter.files[self.new_path], "x = 1\n")

    def test_a_create_inside_the_fileset_reaches_the_tool_through_the_client(self):
        client = self._client()

        result = client.call(
            tool_registry.CREATE,
            {"repo_name": "alpha", "path": "content/new.py", "content": "x = 1\n"},
        )

        self.assertTrue(result.ok)
        self.assertEqual(self.adapter.files[self.new_path], "x = 1\n")

    def test_a_path_outside_the_fileset_is_refused_and_named(self):
        client = self._client()

        result = client.call(
            tool_registry.UPDATE,
            {"repo_name": "beta", "path": "lib.py", "content": "x"},
        )

        self.assertFalse(result.ok)
        self.assertIn("beta/lib.py", result.error)

    def test_a_create_outside_the_fileset_refuses_its_parent_by_name(self):
        """The refusal names the parent rather than the target, because the
        parent is the directory the fileset was measured against.
        """
        client = self._client()

        result = client.call(
            tool_registry.CREATE,
            {"repo_name": "alpha", "path": "other/thing.py", "content": "x"},
        )

        self.assertFalse(result.ok)
        self.assertIn("alpha/other", result.error)

    def test_a_target_under_an_excluded_parent_is_refused(self):
        client = self._client(self._agent(self._fileset(
            ["alpha/content"], ["alpha/content/"]
        )))

        result = client.call(
            tool_registry.CREATE,
            {"repo_name": "alpha", "path": "content/new.py", "content": "x"},
        )

        self.assertFalse(result.ok)
        self.assertIn("content/new.py", result.error)

    def test_update_refuses_a_path_that_does_not_exist(self):
        result = mcp_hello.update("alpha", "content/ghost.py", "x = 1\n")

        self.assertEqual(result["status"], "error")
        self.assertIn("content/ghost.py", result["error"])
        self.assertIn("no such file", result["error"])

    def test_delete_refuses_a_path_that_does_not_exist(self):
        result = mcp_hello.delete("alpha", "content/ghost.py")

        self.assertEqual(result["status"], "error")
        self.assertIn("content/ghost.py", result["error"])
        self.assertIn("no such file", result["error"])

    def test_create_refuses_a_path_that_already_exists(self):
        result = mcp_hello.create("alpha", "content/main.py", "x = 1\n")

        self.assertEqual(result["status"], "error")
        self.assertIn("already exists", result["error"])
        self.assertEqual(self.adapter.files[self.main_path], "old\n")

    def test_no_agent_bound_refuses_every_write(self):
        with self._unbound():
            results = (
                mcp_hello.create("alpha", "content/new.py", "x = 1\n"),
                mcp_hello.update("alpha", "content/main.py", "x = 1\n"),
                mcp_hello.delete("alpha", "content/main.py"),
            )

        for result in results:
            self.assertEqual(result["status"], "error")
            self.assertIn("agent", result["error"])
            self.assertIn("fileset", result["error"])

        self.assertEqual(self.adapter.files[self.main_path], "old\n")

    def test_an_unbound_refusal_does_not_read_as_a_missing_configuration(self):
        """The gate proceeds on an absent agent, so the tool has to say the
        fileset is unmeasurable rather than reporting absent configuration.
        """
        with self._unbound():
            error = mcp_hello.create("alpha", "content/new.py", "x = 1\n")["error"]

        self.assertNotIn("not configured", error)
        self.assertNotIn("missing configuration", error)
        self.assertNotIn("no render context", error)

    def test_an_escaping_path_is_refused_and_names_the_target(self):
        result = mcp_hello.create("alpha", "../outside.py", "x = 1\n")

        self.assertEqual(result["status"], "error")
        self.assertIn("../outside.py", result["error"])
        self.assertIn("..", result["error"])

    def test_an_absolute_path_is_refused_rather_than_joined(self):
        result = mcp_hello.create("alpha", "/etc/passwd", "x = 1\n")

        self.assertEqual(result["status"], "error")
        self.assertIn("project-relative", result["error"])

    def test_an_empty_path_is_refused_by_name_on_every_write(self):
        for call in (
            lambda: mcp_hello.create("alpha", "  ", "x"),
            lambda: mcp_hello.update("alpha", "", "x"),
            lambda: mcp_hello.delete("alpha", ""),
        ):
            with self.subTest(call=call):
                self.assertIn("path", call()["error"])

    def test_an_empty_repo_name_is_refused_by_name(self):
        result = mcp_hello.create("", "content/new.py", "x = 1\n")

        self.assertIn("repo_name", result["error"])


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