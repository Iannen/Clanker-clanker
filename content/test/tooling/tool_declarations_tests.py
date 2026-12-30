import inspect
import sys
import unittest
from types import SimpleNamespace
from typing import get_args, get_origin, get_type_hints
from unittest import mock

from backend.controller import inject_tool_definitions
from backend.tooling import MCPClient, tool_registry

import mcp_hello

from stubs import _FakeAdapter


_JSON_TYPES = {str: "string", bool: "boolean", int: "integer", float: "number"}


def _json_type(hint) -> str | None:
    if get_origin(hint) is not None:
        candidates = [arg for arg in get_args(hint) if arg is not type(None)]
        return _JSON_TYPES.get(candidates[0]) if candidates else None
    return _JSON_TYPES.get(hint)


def _derived_schema(fn) -> dict:
    hints = get_type_hints(fn)
    properties: dict[str, str] = {}
    required: list[str] = []
    for name, param in inspect.signature(fn).parameters.items():
        declared = _json_type(hints.get(name))
        if declared is not None:
            properties[name] = declared
        if param.default is inspect.Parameter.empty:
            required.append(name)
    return {"properties": properties, "required": required}


def _registered_tool_names() -> list[str]:
    decorated: list[object] = []

    class _StubMCPServer:
        def tool(self):
            def decorate(fn):
                decorated.append(fn)
                return fn

            return decorate

    with mock.patch.dict(
        "sys.modules",
        {"mcp.server.mcpserver": SimpleNamespace(MCPServer=lambda name: _StubMCPServer())},
    ):
        mcp_hello.build_server()
    return [fn.__name__ for fn in decorated]


def _offered_names(definitions) -> list[str]:
    return [entry["function"]["name"] for entry in definitions]


class TestRegistry(unittest.TestCase):

    def test_get_repos_is_declared_with_no_parameters(self):
        parameters = tool_registry.lookup(tool_registry.REPO_LIST)["parameters"]
        self.assertEqual(parameters["properties"], {})
        self.assertFalse(parameters["additionalProperties"])

    def test_hello_world_is_no_longer_declared(self):
        self.assertFalse(hasattr(tool_registry, "HELLO_WORLD"))
        self.assertIsNone(tool_registry.lookup("hello_world"))

    def test_show_is_declared_with_two_required_string_arguments(self):
        parameters = tool_registry.lookup("show")["parameters"]
        self.assertEqual(sorted(parameters["properties"]), ["path", "repo_name"])
        self.assertEqual(
            {name: spec["type"] for name, spec in parameters["properties"].items()},
            {"repo_name": "string", "path": "string"},
        )
        self.assertEqual(sorted(parameters["required"]), ["path", "repo_name"])
        self.assertFalse(parameters["additionalProperties"])

    def test_the_three_writes_are_declared_with_their_guards(self):
        """Each declaration states the guard it is subject to, and that the path
        is project-relative and resolved against the repository. A model that
        cannot see the guard cannot choose between the three."""
        expected = {
            tool_registry.CREATE: ["content", "path", "repo_name"],
            tool_registry.UPDATE: ["content", "path", "repo_name"],
            tool_registry.DELETE: ["path", "repo_name"],
        }
        for name, required in expected.items():
            with self.subTest(tool=name):
                schema = tool_registry.lookup(name)
                self.assertIsNotNone(schema)
                parameters = schema["parameters"]
                self.assertEqual(sorted(parameters["required"]), required)
                self.assertFalse(parameters["additionalProperties"])

        self.assertIn("refuses a path that already exists",
                      tool_registry.lookup(tool_registry.CREATE)["description"])
        self.assertIn("refuses a path that does not exist",
                      tool_registry.lookup(tool_registry.UPDATE)["description"])
        self.assertIn("refuses a path that does not exist",
                      tool_registry.lookup(tool_registry.DELETE)["description"])

    def test_delete_takes_no_content(self):
        parameters = tool_registry.lookup(tool_registry.DELETE)["parameters"]
        self.assertNotIn("content", parameters["properties"])
        self.assertEqual(
            {name: spec["type"] for name, spec in parameters["properties"].items()},
            {"repo_name": "string", "path": "string"},
        )

    def test_the_write_descriptions_state_the_path_is_project_relative(self):
        for name in (tool_registry.CREATE, tool_registry.UPDATE, tool_registry.DELETE):
            with self.subTest(tool=name):
                description = tool_registry.lookup(name)["description"]
                self.assertIn("project-relative", description)
                self.assertIn("repo_name", description)

    def test_git_status_takes_a_repository_and_no_ref(self):
        parameters = tool_registry.lookup(tool_registry.GIT_STATUS)["parameters"]
        self.assertEqual(sorted(parameters["properties"]), ["repo_name"])
        self.assertEqual(sorted(parameters["required"]), ["repo_name"])
        self.assertNotIn("ref", parameters["properties"])
        self.assertFalse(parameters["additionalProperties"])
        self.assertIn("checked out", tool_registry.lookup(tool_registry.GIT_STATUS)["description"])

    def test_the_git_tool_descriptions_state_what_they_compare(self):
        self.assertIn("base", tool_registry.lookup(tool_registry.GIT_DIFF)["description"])
        self.assertIn("target", tool_registry.lookup(tool_registry.GIT_DIFF)["description"])
        branches = tool_registry.lookup(tool_registry.GIT_BRANCHES)["description"]
        self.assertIn("prefix", branches)
        self.assertNotIn("compare `prefix`", branches)
        for name in (tool_registry.GIT_CAN_MERGE, tool_registry.GIT_CAN_REBASE):
            description = tool_registry.lookup(name)["description"]
            self.assertIn("child", description)
            self.assertIn("parent", description)

    def test_the_optional_arguments_are_optional_in_the_declaration(self):
        diff = tool_registry.lookup(tool_registry.GIT_DIFF)["parameters"]
        self.assertNotIn("patch", diff["required"])
        self.assertEqual(diff["properties"]["patch"]["type"], "boolean")
        self.assertEqual(
            sorted(diff["required"]), ["base", "repo_name", "target"]
        )

        branches = tool_registry.lookup(tool_registry.GIT_BRANCHES)["parameters"]
        self.assertNotIn("prefix", branches["required"])
        self.assertEqual(branches["properties"]["prefix"]["type"], "string")
        self.assertEqual(sorted(branches["required"]), ["repo_name"])

    def test_the_declaration_shape_is_the_one_a_completions_request_expects(self):
        for entry in tool_registry.tool_definitions():
            self.assertEqual(entry["type"], "function")
            self.assertIn("function", entry)
            self.assertTrue(entry["function"]["name"])

    def test_doc_edit_takes_a_document_and_content_and_no_section(self):
        """The declaration refuses unknown keys, which is what makes a
        model-supplied ``section_header`` an argument the call is refused on
        rather than one silently ignored.
        """
        parameters = tool_registry.lookup(tool_registry.DOC_EDIT)["parameters"]
        self.assertEqual(sorted(parameters["properties"]), ["content", "doc_name"])
        self.assertEqual(
            {name: spec["type"] for name, spec in parameters["properties"].items()},
            {"doc_name": "string", "content": "string"},
        )
        self.assertEqual(sorted(parameters["required"]), ["content", "doc_name"])
        self.assertNotIn("section_header", parameters["properties"])
        self.assertNotIn("repo_name", parameters["properties"])
        self.assertNotIn("path", parameters["properties"])
        self.assertFalse(parameters["additionalProperties"])

    def test_the_definitions_can_be_restricted_by_name(self):
        restricted = tool_registry.tool_definitions([tool_registry.SHOW])
        self.assertEqual(
            [entry["function"]["name"] for entry in restricted], [tool_registry.SHOW]
        )

    def test_lookup_resolves_a_declared_name_and_refuses_an_unknown_one(self):
        self.assertIsNotNone(tool_registry.lookup(tool_registry.SHOW))
        self.assertIsNotNone(tool_registry.lookup(tool_registry.REPO_LIST))
        self.assertIsNotNone(tool_registry.lookup(tool_registry.CREATE))
        self.assertIsNone(tool_registry.lookup("hello_world"))
        self.assertIsNone(tool_registry.lookup("no_such_tool"))

    def test_the_registry_imports_without_python_mcp(self):
        with mock.patch.dict("sys.modules", {"mcp": None, "mcp.server": None}):
            names = [
                entry["function"]["name"] for entry in tool_registry.tool_definitions()
            ]
            self.assertIn(tool_registry.SHOW, names)
            self.assertIn(tool_registry.REPO_LIST, names)
            self.assertFalse(mcp_hello.python_mcp_available())

    def test_the_probe_and_the_constructor_target_the_same_module(self):
        """The predicate under test is the subject here, so no library gate applies.

        Every branch is driven through ``sys.modules``, so this touches no
        installed package. Gating it on ``python_mcp_available()`` removes the
        only evidence of a break in the probe itself, and reports as skipped on a
        bare checkout.
        """
        leaf = SimpleNamespace(MCPServer=object)
        server_pkg = SimpleNamespace(mcpserver=leaf)
        with mock.patch.dict(
            "sys.modules",
            {
                "mcp": SimpleNamespace(server=server_pkg),
                "mcp.server": server_pkg,
                "mcp.server.mcpserver": leaf,
            },
        ):
            self.assertTrue(mcp_hello.python_mcp_available())

        with mock.patch.dict(
            "sys.modules",
            {
                "mcp": SimpleNamespace(server=SimpleNamespace(mcpserver=None)),
                "mcp.server": server_pkg,
                "mcp.server.mcpserver": None,
            },
        ):
            self.assertFalse(mcp_hello.python_mcp_available())

    @unittest.skipUnless(
        mcp_hello.python_mcp_available(),
        "python-mcp is not importable in this environment",
    )
    def test_the_installed_package_exposes_the_symbol_the_constructor_imports(self):
        import mcp.server.mcpserver as probed

        self.assertTrue(hasattr(probed, "MCPServer"))


class TestDeclarationAgreement(unittest.TestCase):

    IMPLEMENTATIONS = {
        tool_registry.SHOW: mcp_hello.show,
        tool_registry.SECTION_EDIT: mcp_hello.section_edit,
        tool_registry.DOC_EDIT: mcp_hello.doc_edit,
        tool_registry.CREATE: mcp_hello.create,
        tool_registry.UPDATE: mcp_hello.update,
        tool_registry.DELETE: mcp_hello.delete,
        tool_registry.REPO_LIST: mcp_hello.get_repos,
        tool_registry.REPO_MANIFEST: mcp_hello.repo_manifest,
        tool_registry.RUN_TESTS: mcp_hello.run_tests,
        tool_registry.GIT_STATUS: mcp_hello.git_status,
        tool_registry.GIT_DIFF: mcp_hello.git_diff,
        tool_registry.GIT_BRANCHES: mcp_hello.git_branches,
        tool_registry.GIT_CAN_MERGE: mcp_hello.git_can_merge,
        tool_registry.GIT_CAN_REBASE: mcp_hello.git_can_rebase,
    }

    def test_every_declared_tool_has_an_implementation(self):
        self.assertEqual(
            sorted(self.IMPLEMENTATIONS), sorted(tool_registry.TOOL_SCHEMAS)
        )

    def test_the_arguments_agree_with_the_signatures(self):
        for name, fn in self.IMPLEMENTATIONS.items():
            with self.subTest(tool=name):
                declared = tool_registry.lookup(name)["parameters"]
                derived = _derived_schema(fn)

                self.assertEqual(
                    {
                        key: spec["type"]
                        for key, spec in declared["properties"].items()
                    },
                    derived["properties"],
                )

                self.assertEqual(
                    sorted(declared.get("required", [])),
                    sorted(derived["required"]),
                )

    def test_the_writes_are_named_their_declared_names(self):
        """``build_server`` registers the function itself, so the name the model is
        told it may call is the function's ``__name__``.
        """
        self.assertEqual(mcp_hello.create.__name__, tool_registry.CREATE)
        self.assertEqual(mcp_hello.update.__name__, tool_registry.UPDATE)
        self.assertEqual(mcp_hello.delete.__name__, tool_registry.DELETE)

    def test_get_repos_takes_nothing(self):
        self.assertEqual(_derived_schema(mcp_hello.get_repos), {
            "properties": {},
            "required": [],
        })

    def test_git_status_cannot_be_called_with_a_ref(self):
        self.assertNotIn("ref", inspect.signature(mcp_hello.git_status).parameters)

        mcp_hello.bind_disk_adapter(_FakeAdapter())
        result = MCPClient(
            mcp_hello.InProcessChannel(mcp_hello.build_dispatch(_FakeAdapter()))
        ).call(
            tool_registry.GIT_STATUS, {"repo_name": "alpha", "ref": "main"}
        )
        self.assertFalse(result.ok)
        self.assertIn("ref", result.error)

    def test_the_two_optional_arguments_are_absent_from_both_sides(self):
        self.assertNotIn(
            "patch", _derived_schema(mcp_hello.git_diff)["required"]
        )
        self.assertIn("patch", _derived_schema(mcp_hello.git_diff)["properties"])
        self.assertEqual(
            _derived_schema(mcp_hello.git_branches)["properties"]["prefix"], "string"
        )


class TestToolSetAgreement(unittest.TestCase):

    def tearDown(self):
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())

    def test_build_server_and_build_dispatch_expose_the_same_tool_names(self):
        mcp_hello.bind_disk_adapter(_FakeAdapter())
        self.assertEqual(
            sorted(_registered_tool_names()),
            sorted(mcp_hello.build_dispatch()),
        )
        self.assertEqual(
            sorted(mcp_hello.build_dispatch()),
            sorted(tool_registry.TOOL_SCHEMAS),
        )

    def test_without_an_adapter_the_channel_serves_nothing(self):
        mcp_hello.bind_disk_adapter(None)
        self.assertEqual(_registered_tool_names(), [])
        self.assertEqual(sorted(mcp_hello.build_dispatch()), [])
        self.assertEqual(mcp_hello.active_tools(), [])

    def test_an_unbound_channel_raises_on_every_declared_name(self):
        mcp_hello.bind_disk_adapter(None)
        channel = mcp_hello.InProcessChannel()
        for name in tool_registry.TOOL_SCHEMAS:
            self.assertRaises(KeyError, channel.call_tool, name, {})

    def test_the_document_family_and_the_writes_are_registered_process_wide(self):
        mcp_hello.bind_disk_adapter(_FakeAdapter())
        registered = [name for name, _fn in mcp_hello.active_tools()]
        for name in (
            tool_registry.SECTION_EDIT,
            tool_registry.DOC_EDIT,
            tool_registry.CREATE,
            tool_registry.UPDATE,
            tool_registry.DELETE,
        ):
            self.assertIn(name, registered)
        self.assertEqual(
            sorted(_registered_tool_names()),
            sorted(tool_registry.TOOL_SCHEMAS),
        )

    def test_tool_is_used_as_a_decorator_factory(self):
        constructed: list[object] = []
        tool_calls: list[int] = []
        decorated: list[object] = []

        class _StubMCPServer:
            def tool(self):
                tool_calls.append(1)

                def decorate(fn):
                    decorated.append(fn)
                    return fn

                return decorate

        def record_construction(name):
            constructed.append(name)
            return _StubMCPServer()

        mcp_hello.bind_disk_adapter(_FakeAdapter())
        with mock.patch.dict(
            "sys.modules", {"mcp.server.mcpserver": SimpleNamespace(MCPServer=record_construction)}
        ):
            server = mcp_hello.build_server()

        self.assertIsInstance(server, _StubMCPServer)
        self.assertEqual(constructed, [mcp_hello.SERVER_NAME])
        expected = [name for name, _fn in mcp_hello.active_tools()]
        self.assertEqual(len(tool_calls), len(expected))
        self.assertEqual([fn.__name__ for fn in decorated], expected)

    @unittest.skipUnless(
        mcp_hello.python_mcp_available(),
        "python-mcp is not importable in this environment",
    )
    def test_build_server_returns_a_registered_server_from_the_installed_library(self):
        mcp_hello.bind_disk_adapter(_FakeAdapter())
        self.assertIsNotNone(mcp_hello.build_server())


class TestAgentToolWhitelist(unittest.TestCase):

    WHITELIST = (
        tool_registry.SHOW,
        tool_registry.REPO_LIST,
        tool_registry.REPO_MANIFEST,
        tool_registry.RUN_TESTS,
        tool_registry.GIT_STATUS,
        tool_registry.GIT_DIFF,
        tool_registry.GIT_BRANCHES,
        tool_registry.GIT_CAN_MERGE,
        tool_registry.GIT_CAN_REBASE,
    )

    WITHHELD = (
        tool_registry.CREATE,
        tool_registry.UPDATE,
        tool_registry.DELETE,
        tool_registry.SECTION_EDIT,
        tool_registry.DOC_EDIT,
    )

    def setUp(self):
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())
        mcp_hello.bind_disk_adapter(_FakeAdapter())
        self.calls: list[tuple[str, dict]] = []

    def _channel(self):
        def call_tool(name, arguments):
            self.calls.append((name, arguments))
            return f"ran {name}"

        return SimpleNamespace(call_tool=call_tool)

    def _agent(self, tools):
        return SimpleNamespace(tools=list(tools))

    def _offered(self, agent) -> list[str]:
        return _offered_names(
            tool_registry.tool_definitions(tool_registry.permitted_names(agent))
        )

    def test_an_absent_agent_is_offered_everything_and_may_call_anything(self):
        self.assertIsNone(tool_registry.permitted_names(None))
        self.assertIsNone(tool_registry.permitted_names(SimpleNamespace(tools=None)))
        self.assertEqual(self._offered(None), _offered_names(tool_registry.tool_definitions()))
        for name in tool_registry.TOOL_SCHEMAS:
            with self.subTest(tool=name):
                self.assertTrue(tool_registry.permits(None, name))
                self.calls.clear()
                result = MCPClient(self._channel(), agent=None).call(name, {})
                self.assertTrue(result.ok)
                self.assertEqual([n for n, _args in self.calls], [name])

    def test_a_whitelisted_agent_is_offered_only_its_names(self):
        agent = self._agent(self.WHITELIST)
        self.assertEqual(self._offered(agent), list(self.WHITELIST))
        for name in self.WITHHELD:
            with self.subTest(tool=name):
                self.assertNotIn(name, self._offered(agent))

    def test_a_withheld_name_returns_a_failed_result_rather_than_executing(self):
        agent = self._agent(self.WHITELIST)
        for name in self.WITHHELD:
            with self.subTest(tool=name):
                self.calls.clear()
                result = MCPClient(self._channel(), agent=agent).call(name, {})
                self.assertFalse(result.ok)
                self.assertIn("not permitted", result.error)
                self.assertIn(name, result.error)
                self.assertIn(
                    f"MCP tool call failed: {result.error}", result.as_tool_content()
                )
                self.assertEqual(self.calls, [])

    def test_the_advertised_set_and_the_permitted_set_cannot_drift(self):
        agent = self._agent(self.WHITELIST)
        offered = set(self._offered(agent))
        client = MCPClient(self._channel(), agent=agent)
        for name in tool_registry.TOOL_SCHEMAS:
            with self.subTest(tool=name):
                permitted = tool_registry.permits(agent, name)
                self.assertEqual(name in offered, permitted)
                self.calls.clear()
                self.assertEqual(client.call(name, {}).ok, permitted)
                self.assertEqual(
                    [n for n, _args in self.calls], [name] if permitted else []
                )

    def test_an_agent_restricted_to_nothing_is_offered_an_empty_set(self):
        agent = self._agent([])
        self.assertEqual(tool_registry.permitted_names(agent), [])
        self.assertEqual(self._offered(agent), [])

        body = {"messages": [{"role": "user", "content": "hi"}]}
        client = MCPClient(self._channel(), agent=agent)
        injected = inject_tool_definitions(body, client, {"agent": agent})
        self.assertEqual(injected["tools"], [])
        self.assertNotIn("agent", injected)
        self.assertEqual(injected["messages"], body["messages"])

    def test_an_unrestricted_agent_is_advertised_the_whole_registry(self):
        """No restriction is not a withheld set: the request carries the whole
        registry exactly as it did before an agent named any tool.
        """
        body = {"messages": [{"role": "user", "content": "hi"}]}
        client = MCPClient(self._channel(), agent=None)
        every = _offered_names(tool_registry.tool_definitions())

        for context in ({}, None, {"agent": None}):
            with self.subTest(context=context):
                injected = inject_tool_definitions(body, client, context)
                self.assertEqual(_offered_names(injected["tools"]), every)
                self.assertEqual(injected["messages"], body["messages"])

        unrestricted = inject_tool_definitions(
            body, MCPClient(self._channel(), agent=self._agent(self.WHITELIST)),
            {"agent": self._agent(self.WHITELIST)},
        )
        self.assertEqual(_offered_names(unrestricted["tools"]), list(self.WHITELIST))


class TestAgentPathScope(unittest.TestCase):

    WALK = (
        "alpha/content/backend/x.py",
        "alpha/README.md",
        "beta/lib.py",
    )

    PATH_TOOLS = (
        tool_registry.SHOW,
        tool_registry.CREATE,
        tool_registry.UPDATE,
        tool_registry.DELETE,
        tool_registry.REPO_MANIFEST,
    )

    NO_PATH_TOOLS = (
        tool_registry.REPO_LIST,
        tool_registry.RUN_TESTS,
        tool_registry.GIT_STATUS,
        tool_registry.GIT_DIFF,
        tool_registry.GIT_BRANCHES,
        tool_registry.GIT_CAN_MERGE,
        tool_registry.GIT_CAN_REBASE,
    )

    def setUp(self):
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())
        self.adapter = _ScopedAdapter(self.WALK)
        mcp_hello.bind_disk_adapter(self.adapter)
        self.calls: list[tuple[str, dict]] = []

    def _channel(self):
        def call_tool(name, arguments):
            self.calls.append((name, arguments))
            return f"ran {name}"

        return SimpleNamespace(call_tool=call_tool)

    def _fileset(self, includes, excludes=None):
        return SimpleNamespace(
            includes=[SimpleNamespace(value=value) for value in includes],
            excludes=[SimpleNamespace(value=value) for value in (excludes or [])],
        )

    def _agent(self, fileset=None, home="<PROJECTS>", tools=None):
        return SimpleNamespace(
            name="agent",
            home=home,
            fileset=fileset,
            tools=list(tools) if tools is not None else None,
        )

    def _client(self, agent):
        return MCPClient(self._channel(), agent=agent, adapter=self.adapter)

    def test_no_fileset_permits_the_whole_walk(self):
        agent = self._agent(fileset=None)
        for repo_name, path in (
            ("alpha", "content/backend/x.py"),
            ("alpha", "README.md"),
            ("beta", "lib.py"),
        ):
            with self.subTest(path=path):
                self.calls.clear()
                result = self._client(agent).call(
                    tool_registry.SHOW, {"repo_name": repo_name, "path": path}
                )
                self.assertTrue(result.ok)
                self.assertEqual([n for n, _args in self.calls], [tool_registry.SHOW])

    def test_a_declared_fileset_permits_includes_minus_excludes(self):
        agent = self._agent(fileset=self._fileset(["alpha"], ["alpha/README.md"]))
        client = self._client(agent)

        permitted = client.call(
            tool_registry.SHOW,
            {"repo_name": "alpha", "path": "content/backend/x.py"},
        )
        self.assertTrue(permitted.ok)

        for repo_name, path in (("alpha", "README.md"), ("beta", "lib.py")):
            with self.subTest(path=path):
                self.calls.clear()
                refused = client.call(
                    tool_registry.SHOW, {"repo_name": repo_name, "path": path}
                )
                self.assertFalse(refused.ok)
                self.assertIn(f"{repo_name}/{path}", refused.error)
                self.assertEqual(self.calls, [])

    def test_an_empty_include_list_refuses_every_path_taking_call(self):
        agent = self._agent(fileset=self._fileset([]))
        client = self._client(agent)
        for name in self.PATH_TOOLS:
            with self.subTest(tool=name):
                self.calls.clear()
                refused = client.call(
                    name, {"repo_name": "alpha", "path": "README.md"}
                )
                self.assertFalse(refused.ok)
                self.assertIn("alpha/README.md", refused.error)
                self.assertEqual(self.calls, [])

    def test_a_tool_taking_no_path_is_not_gated_by_the_fileset(self):
        agent = self._agent(fileset=self._fileset([]))
        client = self._client(agent)
        for name in self.NO_PATH_TOOLS:
            with self.subTest(tool=name):
                self.calls.clear()
                result = client.call(name, {"repo_name": "alpha"})
                self.assertTrue(result.ok)
                self.assertEqual([n for n, _args in self.calls], [name])

    def test_an_unrestricted_agent_names_no_path_it_may_not_read(self):
        for name in self.PATH_TOOLS:
            with self.subTest(tool=name):
                self.calls.clear()
                result = self._client(self._agent(fileset=None)).call(
                    name, {"repo_name": "beta", "path": "lib.py"}
                )
                self.assertTrue(result.ok)

    def test_a_path_outside_the_walk_never_reaches_the_channel(self):
        agent = self._agent(fileset=self._fileset(["alpha"]))
        client = self._client(agent)

        self.calls.clear()
        self.assertTrue(
            client.call(
                tool_registry.SHOW,
                {"repo_name": "alpha", "path": "README.md"},
            ).ok
        )
        self.assertEqual(self.calls, [(tool_registry.SHOW, {
            "repo_name": "alpha", "path": "README.md"
        })])

        self.calls.clear()
        refused = client.call(
            tool_registry.SHOW, {"repo_name": "beta", "path": "lib.py"}
        )
        self.assertFalse(refused.ok)
        self.assertEqual(self.calls, [])

    def test_the_refusal_reaches_the_model_through_the_tool_content(self):
        agent = self._agent(fileset=self._fileset(["alpha"]))
        result = self._client(agent).call(
            tool_registry.SHOW, {"repo_name": "beta", "path": "lib.py"}
        )
        self.assertIn("beta/lib.py", result.as_tool_content())


class _ScopedAdapter:
    def __init__(self, paths):
        self._paths = list(paths)
        self.calls: list[tuple[str, list[str] | None]] = []

    def get_project_directories(self):
        return ["alpha", "beta"]

    def get_project_root(self, repo_name):
        return f"/tmp/{repo_name}"

    def get_dir_manifest(self, basepath_token, rel_roots=None):
        self.calls.append((basepath_token, rel_roots))
        return set(self._paths)


if __name__ == "__main__":
    unittest.main()