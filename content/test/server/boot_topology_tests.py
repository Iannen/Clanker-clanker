import builtins
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backend.core import ClankerAssets, PathTokens
from backend.tooling import MCPClient, tool_registry

import mcp_hello

from stubs import _FakeAdapter, _FakeReader

_SERVER_SOURCE = Path(__file__).resolve().parent.parent.parent / "clank-server.py"

_CANARY_REL = str(ClankerAssets.Configs.sys_cfg)[len(PathTokens.ALIB) + 1:]


@lru_cache(maxsize=1)
def _clank_server_module():
    path = Path(__file__).resolve().parents[2] / "clank-server.py"
    spec = importlib.util.spec_from_file_location("clank_server_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _TopologyFixture(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()

        self.code_root = root / "app" / "content"
        self.asset_root = root / "app"
        self.projects_root = root / "repos"

        self.asset_root.mkdir(parents=True, exist_ok=True)
        self.code_root.mkdir(parents=True, exist_ok=True)
        self.projects_root.mkdir(parents=True, exist_ok=True)
        self._seed_canary(self.asset_root)

    def _seed_canary(self, asset_root: Path) -> Path:
        canary = asset_root / _CANARY_REL
        canary.parent.mkdir(parents=True, exist_ok=True)
        canary.write_text("stub: true\n", encoding="utf-8")
        return canary

    def _env(self, **overrides) -> dict:
        env = {
            "CLANKER_ASSET_ROOT": str(self.asset_root),
            "CLANKER_PROJECTS_ROOT": str(self.projects_root),
        }
        env.update(overrides)
        return env

    def load_server(self, code_root: Path, env: dict, run_as_main: bool = False) -> dict:
        source = _SERVER_SOURCE.read_text(encoding="utf-8")
        namespace = {
            "__name__": "__main__" if run_as_main else "clank_server_under_test",
            "__file__": str(code_root / "clank-server.py"),
            "__builtins__": builtins,
        }
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        exec(compile(source, str(_SERVER_SOURCE), "exec"), namespace)
        return namespace


class TestRootResolution(_TopologyFixture):

    # clank-server.py is loaded two ways and both are needed. load_server execs
    # _SERVER_SOURCE into a fresh namespace per case, which is what gives each
    # case its own cleared os.environ and its __main__ name. _clank_server_module
    # caches one importlib module instead, so the cases below can patch live
    # attributes on it in place.

    def test_asset_root_from_env_wins(self):
        elsewhere = self.projects_root.parent / "elsewhere"
        elsewhere.mkdir()
        ns = self.load_server(
            self.code_root, self._env(CLANKER_ASSET_ROOT=str(elsewhere))
        )
        self.assertEqual(ns["_resolve_asset_root"](self.code_root), elsewhere.resolve())

    def test_asset_root_defaults_to_the_code_root_parent(self):
        env = self._env()
        env.pop("CLANKER_ASSET_ROOT")
        ns = self.load_server(self.code_root, env)
        self.assertEqual(ns["_resolve_asset_root"](self.code_root), self.code_root.parent.resolve())

    def test_projects_root_from_env_wins(self):
        ns = self.load_server(self.code_root, self._env())
        self.assertEqual(ns["_resolve_projects_root"](self.code_root), self.projects_root)

    def test_projects_root_unset_in_the_container_is_refused(self):
        env = self._env()
        env.pop("CLANKER_PROJECTS_ROOT")
        env["CLANKER_CONTAINER_BUILD"] = "1"
        ns = self.load_server(self.code_root, env)

        with self.assertRaises(SystemExit) as ctx:
            ns["_resolve_projects_root"](self.code_root)
        self.assertIn("CLANKER_PROJECTS_ROOT", str(ctx.exception.code))

    def test_container_flag_is_truthy_only_for_the_exact_value(self):
        for value in ("0", "true", "yes", ""):
            with self.subTest(value=value):
                env = self._env()
                env.pop("CLANKER_PROJECTS_ROOT")
                env["CLANKER_CONTAINER_BUILD"] = value
                ns = self.load_server(self.code_root, env)
                self.assertFalse(ns["CONTAINER_BUILD"])
                self.assertEqual(
                    ns["_resolve_projects_root"](self.code_root),
                    self.code_root.parent.parent,
                )

    def test_projects_root_fallback_outside_the_container(self):
        env = self._env()
        env.pop("CLANKER_PROJECTS_ROOT")
        ns = self.load_server(self.code_root, env)
        self.assertEqual(ns["_resolve_projects_root"](self.code_root), self.code_root.parent.parent)


class TestTopologyRefusals(_TopologyFixture):

    def _assert_topology(self, ns, asset_root=None, projects_root=None):
        ns["_assert_topology"](
            self.code_root,
            asset_root if asset_root is not None else self.asset_root,
            projects_root if projects_root is not None else self.projects_root,
        )

    def test_valid_topology_passes(self):
        ns = self.load_server(self.code_root, self._env())
        self._assert_topology(ns)

    def test_filesystem_root_as_projects_root_is_refused(self):
        ns = self.load_server(self.code_root, self._env())
        with self.assertRaises(SystemExit) as ctx:
            self._assert_topology(ns, projects_root=Path("/"))
        self.assertIn(str(Path("/")), str(ctx.exception.code))

    def test_projects_root_that_is_not_a_directory_is_refused(self):
        missing = self.projects_root.parent / "absent"
        ns = self.load_server(self.code_root, self._env())
        with self.assertRaises(SystemExit) as ctx:
            self._assert_topology(ns, projects_root=missing)
        self.assertIn(str(missing), str(ctx.exception.code))

    def test_projects_root_pointing_at_a_file_is_refused(self):
        not_a_dir = self.asset_root / _CANARY_REL
        ns = self.load_server(self.code_root, self._env())
        with self.assertRaises(SystemExit) as ctx:
            self._assert_topology(ns, projects_root=not_a_dir)
        self.assertIn(str(not_a_dir), str(ctx.exception.code))

    def test_code_root_nested_under_projects_root_is_refused_in_the_container_only(self):
        nested = self.asset_root
        self.assertTrue(self.code_root.is_relative_to(nested))

        ns = self.load_server(self.code_root, self._env(CLANKER_CONTAINER_BUILD="1"))
        with self.assertRaises(SystemExit) as ctx:
            self._assert_topology(ns, projects_root=nested)
        self.assertIn(str(nested), str(ctx.exception.code))

        ns = self.load_server(self.code_root, self._env())
        self.assertFalse(ns["CONTAINER_BUILD"])
        self._assert_topology(ns, projects_root=nested)

    def test_missing_canary_is_refused(self):
        bare = self.projects_root.parent / "asset-without-a-library"
        bare.mkdir()
        ns = self.load_server(self.code_root, self._env())
        with self.assertRaises(SystemExit) as ctx:
            self._assert_topology(ns, asset_root=bare)
        self.assertIn(str(bare / _CANARY_REL), str(ctx.exception.code))

    def test_canary_derivation_strips_the_asset_token_prefix(self):
        ns = self.load_server(self.code_root, self._env())
        canary = ns["_asset_canary_path"](self.asset_root)
        self.assertEqual(canary, self.asset_root / _CANARY_REL)
        self.assertTrue(canary.is_file())

    def test_canary_is_refused_rather_than_reinterpreted_when_the_token_is_absent(self):
        ns = self.load_server(self.code_root, self._env())
        ns["ClankerAssets"] = SimpleNamespace(
            Configs=SimpleNamespace(
                sys_cfg=SimpleNamespace(
                    value="content/a_lib/shared-assets/config-fragments/system_cfg.yaml"
                )
            )
        )
        with self.assertRaises(SystemExit) as ctx:
            ns["_asset_canary_path"](self.asset_root)
        self.assertIn(PathTokens.ALIB, str(ctx.exception.code))


class TestBindHostRefusals(_TopologyFixture):

    def _recognised_as_loopback(self, ns):
        return [host for host in ("127.0.0.1", "localhost", "127.5.5.5") if ns["_is_loopback_host"](host)]

    def test_loopback_forms_are_recognised(self):
        ns = self.load_server(self.code_root, self._env())
        self.assertEqual(
            self._recognised_as_loopback(ns),
            ["127.0.0.1", "localhost", "127.5.5.5"],
        )

    def test_reachable_hosts_are_not_recognised(self):
        ns = self.load_server(self.code_root, self._env())
        for host in ("0.0.0.0", "10.0.0.7", "192.168.1.4", "example.ts.net", ""):
            with self.subTest(host=host):
                self.assertFalse(ns["_is_loopback_host"](host))

    def test_ipv6_loopback_is_not_recognised(self):
        ns = self.load_server(self.code_root, self._env())
        self.assertFalse(ns["_is_loopback_host"]("::1"))

    def test_loopback_bind_in_the_container_is_refused(self):
        ns = self.load_server(self.code_root, self._env(CLANKER_CONTAINER_BUILD="1"))
        with self.assertRaises(SystemExit) as ctx:
            ns["_assert_bind_host"]("127.0.0.1")
        message = str(ctx.exception.code)
        self.assertIn("CLANKER_BIND_HOST", message)
        self.assertIn("127.0.0.1", message)

    def test_published_bind_host_in_the_container_passes(self):
        ns = self.load_server(self.code_root, self._env(CLANKER_CONTAINER_BUILD="1"))
        ns["_assert_bind_host"]("0.0.0.0")

    def test_loopback_bind_on_a_checkout_passes(self):
        ns = self.load_server(self.code_root, self._env())
        self.assertFalse(ns["CONTAINER_BUILD"])
        self.assertEqual(ns["BIND_HOST"], "127.0.0.1")
        ns["_assert_bind_host"](ns["BIND_HOST"])


class TestRefusalsEscapeTheExceptionWrapper(_TopologyFixture):

    def test_systemexit_is_not_converted_into_a_traceback_and_exit_one(self):
        env = self._env()
        env.pop("CLANKER_PROJECTS_ROOT")
        env["CLANKER_CONTAINER_BUILD"] = "1"

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                self.load_server(self.code_root, env, run_as_main=True)

        self.assertIsInstance(ctx.exception.code, str)
        self.assertIn("CLANKER_PROJECTS_ROOT", ctx.exception.code)
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_a_refusal_after_bind_setup_still_escapes(self):
        bare = self.projects_root.parent / "no-library"
        bare.mkdir()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                self.load_server(
                    self.code_root,
                    self._env(CLANKER_ASSET_ROOT=str(bare), CLANKER_CONTAINER_BUILD="1"),
                    run_as_main=True,
                )

        self.assertIsInstance(ctx.exception.code, str)
        self.assertIn("canary", ctx.exception.code)
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_loopback_bind_refusal_escapes_before_the_server_is_constructed(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                self.load_server(
                    self.code_root,
                    self._env(CLANKER_BIND_HOST="127.0.0.1", CLANKER_CONTAINER_BUILD="1"),
                    run_as_main=True,
                )

        self.assertIsInstance(ctx.exception.code, str)
        self.assertIn("CLANKER_BIND_HOST", ctx.exception.code)
        self.assertNotIn("Traceback", stderr.getvalue())


class TestTransportFailureKeepsTheChannel(unittest.TestCase):

    def tearDown(self):
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())

    def test_a_transport_that_fails_to_start_still_yields_a_working_channel(self):
        clank_server = _clank_server_module()
        mcp_hello.bind_disk_adapter(_FakeAdapter())

        def refuse(server, *args, **kwargs):
            raise OSError("address already in use")

        served_with: list[object] = []

        def record(server, *args, **kwargs):
            served_with.append(server)
            return refuse(server, *args, **kwargs)

        with mock.patch.object(
            mcp_hello, "build_server", return_value=SimpleNamespace(name="stub")
        ) as build, mock.patch.object(
            mcp_hello, "start_streamable_http", side_effect=record
        ) as serve:
            handle = clank_server._start_mcp_server(_FakeAdapter())

        build.assert_called_once()
        serve.assert_called_once()
        self.assertEqual(len(served_with), 1)

        self.assertIsNotNone(handle)
        self.assertFalse(handle.has_endpoint)
        self.assertFalse(handle.running)
        self.assertIsNone(handle.server)

        with mock.patch.object(mcp_hello, "GitCliReader", _FakeReader):
            result = MCPClient(handle.channel).call(
                tool_registry.GIT_STATUS, {"repo_name": "alpha"}
            )
        self.assertTrue(result.ok)

    def test_a_server_build_failure_also_falls_back_to_the_channel(self):
        clank_server = _clank_server_module()
        mcp_hello.bind_disk_adapter(_FakeAdapter())

        with mock.patch.object(
            mcp_hello, "build_server", side_effect=ImportError("no such symbol")
        ) as build, mock.patch.object(
            mcp_hello, "start_streamable_http"
        ) as serve:
            handle = clank_server._start_mcp_server(_FakeAdapter())

        build.assert_called_once()
        serve.assert_not_called()

        self.assertIsNotNone(handle)
        self.assertFalse(handle.has_endpoint)

    def test_no_handle_only_when_even_the_channel_cannot_be_built(self):
        clank_server = _clank_server_module()
        mcp_hello.bind_disk_adapter(_FakeAdapter())

        with mock.patch.object(
            mcp_hello, "build_server", return_value=SimpleNamespace(name="stub")
        ), mock.patch.object(
            mcp_hello, "start_streamable_http", side_effect=OSError("port taken")
        ), mock.patch.object(
            mcp_hello, "build_channel_handle", side_effect=RuntimeError("no dispatch")
        ):
            handle = clank_server._start_mcp_server(_FakeAdapter())

        self.assertIsNone(handle)

    def test_a_missing_adapter_returns_no_handle_rather_than_an_empty_one(self):
        clank_server = _clank_server_module()
        mcp_hello.bind_disk_adapter(None)

        with mock.patch.object(mcp_hello, "build_server") as build:
            handle = clank_server._start_mcp_server(None)

        build.assert_not_called()
        self.assertIsNone(handle)

    def test_the_missing_adapter_log_names_the_tool_set_that_is_absent(self):
        clank_server = _clank_server_module()
        mcp_hello.bind_disk_adapter(None)

        log = io.StringIO()
        with mock.patch.object(sys, "stdout", log):
            clank_server._start_mcp_server(None)

        text = log.getvalue()
        for name in (
            "show",
            "section_edit",
            "get_repos",
            "git_status",
            "git_diff",
            "git_branches",
            "git_can_merge",
            "git_can_rebase",
        ):
            self.assertIn(name, text)
        self.assertNotIn("'hello_world' only", text)

    def test_the_disk_adapter_is_handed_to_the_channel_that_is_served(self):
        clank_server = _clank_server_module()
        mcp_hello.bind_disk_adapter(None)
        adapter = _FakeAdapter()

        with mock.patch.object(
            mcp_hello, "build_server", return_value=SimpleNamespace(name="stub")
        ), mock.patch.object(
            mcp_hello, "start_streamable_http"
        ) as serve:
            serve.return_value = mcp_hello.ServerHandle.channel_only()
            handle = clank_server._start_mcp_server(adapter)

        self.assertIs(mcp_hello.get_disk_adapter(), adapter)
        self.assertIn(tool_registry.SHOW, mcp_hello.build_dispatch())

        mcp_hello.bind_disk_adapter(None)
        with mock.patch.object(
            mcp_hello, "build_server", side_effect=OSError("no library")
        ), mock.patch.object(
            mcp_hello, "build_channel_handle", wraps=mcp_hello.build_channel_handle
        ) as build_handle:
            clank_server._start_mcp_server(adapter)

        build_handle.assert_called_once_with(disk_adapter=adapter)


if __name__ == "__main__":
    unittest.main()