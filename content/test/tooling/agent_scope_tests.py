import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))

from backend.core import engine_deps
from backend.tooling import agent_scope, tool_registry


WALK = (
    "alpha/content/backend/x.py",
    "alpha/README.md",
    "beta/lib.py",
)

WALK_WITH_SIBLING = (
    "alpha/content/backend/x.py",
    "alpha/README.md",
    "alpha-evil/lib.py",
    "beta/lib.py",
)


class _ScopedAdapter:
    def __init__(self, paths=WALK):
        self._paths = list(paths)
        self.calls: list[tuple[str, list[str] | None]] = []

    def get_project_directories(self):
        return ["alpha", "beta"]

    def get_project_root(self, repo_name):
        return f"/tmp/{repo_name}"

    def get_dir_manifest(self, basepath_token, rel_roots=None):
        self.calls.append((basepath_token, rel_roots))
        return set(self._paths)


class _RaisingAdapter(_ScopedAdapter):
    def __init__(self, exc, paths=WALK):
        super().__init__(paths)
        self._exc = exc

    def get_dir_manifest(self, basepath_token, rel_roots=None):
        raise self._exc


class _RecordingChannel:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments or {}))
        return f"ran {name}"


class TestFilesetPathResolution(unittest.TestCase):

    def setUp(self):
        self.adapter = _ScopedAdapter()

    def _agent(self, fileset=None, home=tool_registry and "<PROJECTS>"):
        return SimpleNamespace(name="agent", home=home, fileset=fileset, tools=None)

    def _fileset(self, includes, excludes=None):
        return SimpleNamespace(
            includes=[SimpleNamespace(value=value) for value in includes],
            excludes=[SimpleNamespace(value=value) for value in (excludes or [])],
        )

    def test_an_absent_fileset_permits_the_whole_walk(self):
        self.assertEqual(
            agent_scope.permitted_paths(self._agent(fileset=None), self.adapter),
            sorted(WALK),
        )

    def test_a_declared_fileset_permits_includes_minus_excludes(self):
        fileset = self._fileset(["alpha"], ["alpha/README.md"])
        self.assertEqual(
            agent_scope.permitted_paths(self._agent(fileset=fileset), self.adapter),
            ["alpha/content/backend/x.py"],
        )

    def test_an_empty_include_list_permits_nothing(self):
        fileset = self._fileset([])
        self.assertEqual(agent_scope.permitted_paths(self._agent(fileset=fileset), self.adapter), [])

    def test_the_walk_is_performed_against_the_agents_home(self):
        agent = self._agent(home="<PROJECTS>")
        agent_scope.permitted_paths(agent, self.adapter)
        self.assertEqual(self.adapter.calls, [("<PROJECTS>", None)])

    def test_prefix_matching_has_no_separator_check(self):
        fileset = self._fileset(["alpha"])
        self.assertEqual(
            agent_scope.permitted_paths(self._agent(fileset=fileset), self.adapter),
            ["alpha/README.md", "alpha/content/backend/x.py"],
        )


class TestScopeRefusal(unittest.TestCase):

    def setUp(self):
        self.adapter = _ScopedAdapter()

    def _fileset(self, includes, excludes=None):
        return SimpleNamespace(
            includes=[SimpleNamespace(value=value) for value in includes],
            excludes=[SimpleNamespace(value=value) for value in (excludes or [])],
        )

    def _agent(self, fileset=None, home="<PROJECTS>"):
        return SimpleNamespace(name="agent", home=home, fileset=fileset, tools=None)

    def test_an_absent_agent_is_unrestricted(self):
        self.assertIsNone(
            agent_scope.scope_refusal(
                None, self.adapter, tool_registry.SHOW,
                {"repo_name": "beta", "path": "lib.py"},
            )
        )

    def test_a_tools_without_a_path_argument_are_not_gated(self):
        agent = self._agent(fileset=self._fileset([]))
        for name in (
            tool_registry.REPO_LIST,
            tool_registry.RUN_TESTS,
            tool_registry.GIT_STATUS,
            tool_registry.GIT_DIFF,
            tool_registry.GIT_BRANCHES,
            tool_registry.GIT_CAN_MERGE,
            tool_registry.GIT_CAN_REBASE,
        ):
            with self.subTest(tool=name):
                self.assertIsNone(
                    agent_scope.scope_refusal(agent, self.adapter, name, {"repo_name": "alpha"})
                )

    def test_the_document_tools_take_no_path_so_nothing_is_gated(self):
        agent = self._agent(fileset=self._fileset([]))
        self.assertIsNone(
            agent_scope.scope_refusal(
                agent, self.adapter, tool_registry.SECTION_EDIT,
                {"doc_name": "a", "section_header": "b", "content": "c"},
            )
        )

    def test_a_joining_path_is_permitted(self):
        agent = self._agent(fileset=self._fileset(["alpha"]))
        self.assertIsNone(
            agent_scope.scope_refusal(
                agent, self.adapter, tool_registry.SHOW,
                {"repo_name": "alpha", "path": "README.md"},
            )
        )

    def test_a_non_joining_path_is_refused_and_named(self):
        agent = self._agent(fileset=self._fileset(["alpha"]))
        refusal = agent_scope.scope_refusal(
            agent, self.adapter, tool_registry.SHOW,
            {"repo_name": "beta", "path": "lib.py"},
        )
        self.assertIsNotNone(refusal)
        self.assertIn("beta/lib.py", refusal)

    def test_a_manifest_call_with_no_repo_name_is_not_gated(self):
        """Load-bearing for the guard comment above it: the only reason a call
        naming no repository escapes the gate is that every tool declaring
        ``path`` also requires ``repo_name``.
        """
        agent = self._agent(fileset=self._fileset([]))
        self.assertIsNone(
            agent_scope.scope_refusal(agent, self.adapter, tool_registry.REPO_MANIFEST, {})
        )

    def test_an_unwalkable_home_is_refused_by_token(self):
        agent = self._agent(fileset=None, home="")
        refusal = agent_scope.scope_refusal(
            agent, self.adapter, tool_registry.SHOW,
            {"repo_name": "alpha", "path": "README.md"},
        )
        self.assertIn("no home", refusal)

    def test_a_home_that_carries_no_token_is_refused(self):
        adapter = _RaisingAdapter(engine_deps.InvalidPathToken())
        refusal = agent_scope.scope_refusal(
            self._agent(fileset=None), adapter, tool_registry.SHOW,
            {"repo_name": "alpha", "path": "README.md"},
        )
        self.assertIn("no recognized path token", refusal)

    def test_a_missing_home_is_refused(self):
        adapter = _RaisingAdapter(engine_deps.NoSuchFile())
        refusal = agent_scope.scope_refusal(
            self._agent(fileset=None), adapter, tool_registry.SHOW,
            {"repo_name": "alpha", "path": "README.md"},
        )
        self.assertIn("does not exist", refusal)

    def test_an_unreadable_home_is_refused(self):
        adapter = _RaisingAdapter(engine_deps.FileAccessError())
        refusal = agent_scope.scope_refusal(
            self._agent(fileset=None), adapter, tool_registry.SHOW,
            {"repo_name": "alpha", "path": "README.md"},
        )
        self.assertIn("could not be read", refusal)

    def test_no_adapter_is_refused(self):
        refusal = agent_scope.scope_refusal(
            self._agent(fileset=None), None, tool_registry.SHOW,
            {"repo_name": "alpha", "path": "README.md"},
        )
        self.assertIn("no disk adapter", refusal)


class TestScopeRefusalUnderstandsDirectories(unittest.TestCase):
    """The permitted set is files only by construction, so a directory argument
    was refused before its handler ran, under every fileset.
    """

    def setUp(self):
        self.adapter = _ScopedAdapter()

    def _fileset(self, includes, excludes=None):
        return SimpleNamespace(
            includes=[SimpleNamespace(value=value) for value in includes],
            excludes=[SimpleNamespace(value=value) for value in (excludes or [])],
        )

    def _agent(self, fileset=None, home="<PROJECTS>"):
        return SimpleNamespace(name="agent", home=home, fileset=fileset, tools=None)

    def _refuse(self, agent, adapter=None, repo="alpha", path=""):
        return agent_scope.scope_refusal(
            agent, adapter if adapter is not None else self.adapter,
            tool_registry.REPO_MANIFEST,
            {"repo_name": repo, "path": path},
        )

    def test_a_directory_holding_permitted_files_is_permitted(self):
        agent = self._agent(fileset=self._fileset(["alpha/content"]))
        self.assertIsNone(self._refuse(agent, path="content/backend"))

    def test_a_directory_holding_no_permitted_file_is_refused(self):
        agent = self._agent(fileset=self._fileset(["alpha/content"]))
        refusal = self._refuse(agent, path="content/frontend")

        self.assertIsNotNone(refusal)
        self.assertIn("alpha/content/frontend", refusal)
        self.assertIn("no permitted file lies beneath it", refusal)

    def test_a_refusal_does_not_read_as_a_fileset_misconfiguration(self):
        """The old wording invited retrying other directories, which is what
        produced the retry loop.
        """
        agent = self._agent(fileset=self._fileset(["alpha/content"]))
        refusal = self._refuse(agent, path="content/frontend")

        self.assertNotIn("not one of them", refusal)
        self.assertNotIn("misconfigur", refusal)

    def test_a_directory_with_permitted_files_beneath_it_is_permitted_with_no_fileset(self):
        agent = self._agent(fileset=None)
        self.assertIsNone(self._refuse(agent, path="content/backend"))

    def test_an_exact_file_member_still_passes(self):
        agent = self._agent(fileset=self._fileset(["alpha"]))
        self.assertIsNone(self._refuse(agent, path="README.md"))

    def test_a_trailing_separator_on_the_argument_does_not_change_the_answer(self):
        agent = self._agent(fileset=self._fileset(["alpha/content"]))
        self.assertIsNone(self._refuse(agent, path="content/backend/"))

    def test_the_ancestor_test_checks_the_separator(self):
        """Include ``alpha-evil`` resolves ``alpha-evil/lib.py`` into the
        permitted set with no separator check, so a bare-prefix ancestry arm
        would read the directory ``alpha`` as holding it.
        """
        adapter = _ScopedAdapter(WALK_WITH_SIBLING)
        agent = self._agent(fileset=self._fileset(["alpha-evil"]))

        self.assertIn(
            "alpha-evil/lib.py", agent_scope.permitted_paths(agent, adapter)
        )
        self.assertIsNone(self._refuse(agent, adapter, repo="alpha-evil", path="lib.py"))
        self.assertIsNotNone(self._refuse(agent, adapter, repo="alpha", path="content"))


class TestCreateTargetIsMeasuredByItsParent(unittest.TestCase):
    """A create names a file that cannot be a member of the permitted set — it
    does not exist, and the set is files only by construction — and can never
    hold files beneath it. Both arms therefore refused every create under an
    include-prefix fileset, which is the normal case.
    """

    def setUp(self):
        self.adapter = _ScopedAdapter()

    def _fileset(self, includes, excludes=None):
        return SimpleNamespace(
            includes=[SimpleNamespace(value=value) for value in includes],
            excludes=[SimpleNamespace(value=value) for value in (excludes or [])],
        )

    def _agent(self, fileset=None, home="<PROJECTS>"):
        return SimpleNamespace(name="agent", home=home, fileset=fileset, tools=None)

    def _create(self, agent, path, adapter=None):
        return agent_scope.scope_refusal(
            agent, adapter if adapter is not None else self.adapter,
            tool_registry.CREATE,
            {"repo_name": "alpha", "path": path, "content": "x = 1\n"},
        )

    def test_a_create_under_a_directory_holding_permitted_files_is_permitted(self):
        agent = self._agent(fileset=self._fileset(["alpha/content/backend"]))

        self.assertIsNone(self._create(agent, "content/backend/new.py"))

    def test_a_create_whose_parent_holds_no_permitted_file_names_the_parent(self):
        agent = self._agent(fileset=self._fileset(["alpha/content/backend"]))
        refusal = self._create(agent, "content/frontend/new.py")

        self.assertIsNotNone(refusal)
        self.assertIn("alpha/content/frontend", refusal)
        self.assertIn("parent", refusal)

    def test_a_create_one_directory_below_the_permitted_tree_is_refused(self):
        """The parent arm permits a create only where a permitted file already
        lies beneath the parent. Nothing on disk beneath ``newdir`` means the
        target is refused rather than scaffolded.
        """
        agent = self._agent(fileset=self._fileset(["alpha/content/backend"]))
        refusal = self._create(agent, "content/backend/newdir/x.py")

        self.assertIsNotNone(refusal)
        self.assertIn("alpha/content/backend/newdir", refusal)

    def test_a_create_whose_target_is_excluded_is_refused(self):
        """The excluded path is gone from the permitted set before the gate
        looks at it, so the declaration is read directly to tell an excluded
        target from one that merely does not exist.
        """
        agent = self._agent(
            fileset=self._fileset(["alpha"], ["alpha/content/backend/secret.py"])
        )
        refusal = self._create(agent, "content/backend/secret.py")

        self.assertIsNotNone(refusal)
        self.assertIn("alpha/content/backend/secret.py", refusal)
        self.assertIn("excludes", refusal)

    def test_an_exclude_under_a_directory_refuses_a_create_beneath_it(self):
        agent = self._agent(
            fileset=self._fileset(["alpha"], ["alpha/content/backend/"])
        )

        self.assertIsNotNone(self._create(agent, "content/backend/new.py"))

    def test_an_exclude_does_not_refuse_a_create_beside_it(self):
        agent = self._agent(
            fileset=self._fileset(["alpha"], ["alpha/content/backend/"])
        )

        self.assertIsNone(self._create(agent, "README.md"))

    def test_the_parent_rule_does_not_widen_update(self):
        agent = self._agent(fileset=self._fileset(["alpha/content/backend"]))
        refusal = agent_scope.scope_refusal(
            agent, self.adapter, tool_registry.UPDATE,
            {"repo_name": "alpha", "path": "content/backend/new.py", "content": "x"},
        )

        self.assertIsNotNone(refusal)
        self.assertIn("alpha/content/backend/new.py", refusal)

    def test_the_parent_rule_does_not_widen_delete(self):
        agent = self._agent(fileset=self._fileset(["alpha/content/backend"]))
        refusal = agent_scope.scope_refusal(
            agent, self.adapter, tool_registry.DELETE,
            {"repo_name": "alpha", "path": "content/backend/new.py"},
        )

        self.assertIsNotNone(refusal)
        self.assertIn("alpha/content/backend/new.py", refusal)

    def test_a_trailing_separator_on_the_create_target_does_not_change_the_answer(self):
        agent = self._agent(fileset=self._fileset(["alpha/content/backend"]))

        self.assertIsNone(self._create(agent, "content/backend/new.py/"))

    def test_a_create_with_no_fileset_is_still_measured_by_its_parent(self):
        agent = self._agent(fileset=None)

        self.assertIsNone(self._create(agent, "content/backend/new.py"))


if __name__ == "__main__":
    unittest.main()