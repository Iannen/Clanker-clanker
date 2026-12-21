"""Behavioural coverage for the boot-time topology refusals.

The entrypoint half of the container-mountable boot item (B) landed with the
suite green and nothing exercising it. These tests drive the real module's own
functions rather than reimplementing the rules, so a change to the refusals
shows up here.

Two mechanics are load-bearing:

- ``clank-server.py`` cannot be imported by name — the hyphen makes it an
  invalid identifier — so the source is compiled and exec'd in a throwaway
  namespace.
- ``CONTAINER_BUILD`` is read at module level, while ``_resolve_asset_root``
  and ``_resolve_projects_root`` read their variables at call time. One patch
  therefore has to be held open across both lifetimes: patching only around the
  exec captures the flag but leaves the call-time reads seeing the real
  environment. Patching ``os.environ`` for the test's duration is the
  equivalent of reloading the module *and* running it.
"""

import builtins
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backend.core import ClankerAssets, PathTokens

_SERVER_SOURCE = Path(__file__).resolve().parent.parent.parent / "clank-server.py"

# Derived from the shipped asset path rather than restated, so a change to the
# asset layout moves the fixtures with it.
_CANARY_REL = str(ClankerAssets.Configs.sys_cfg)[len(PathTokens.ALIB) + 1:]


class _TopologyFixture(unittest.TestCase):
    """A temp tree shaped the way a real deployment is shaped."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()

        self.code_root = root / "app" / "content"
        self.asset_root = root / "app"
        self.projects_root = root / "repos"

        # Outer-to-inner. asset_root precedes code_root because code_root's
        # parents=True would otherwise create it, and mkdir without exist_ok
        # raises on the target that already exists.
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
        """Exec the server source with ``env`` patched for this test's lifetime.

        The patch outlives the exec deliberately. Module-level constants are
        captured during the exec, but ``_resolve_asset_root`` and
        ``_resolve_projects_root`` read their variables when they are called —
        which is after this function returns. A patch scoped to the exec alone
        would leave those reads hitting the real environment.
        """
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

    def test_asset_root_from_env_wins(self):
        # asset_root is not a usable target here: code_root.parent is also
        # asset_root in this fixture, so the fallback would match and the
        # assertion would hold against an implementation that ignored the
        # variable entirely. Point the variable somewhere the fallback cannot
        # reach.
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
                # Not gated on the flag, so the checkout fallback still applies.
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
        nested = self.asset_root  # code_root is app/content, asset_root is app
        self.assertTrue(self.code_root.is_relative_to(nested))

        ns = self.load_server(self.code_root, self._env(CLANKER_CONTAINER_BUILD="1"))
        with self.assertRaises(SystemExit) as ctx:
            self._assert_topology(ns, projects_root=nested)
        self.assertIn(str(nested), str(ctx.exception.code))

        # On a checkout the nesting is legitimate, so the same shape must pass.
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
    """A loopback bind is healthy-looking and unreachable from outside the container.

    The published port forwards to the container, so nothing fails loudly — the
    operator sees a running container and no response. These tests pin the
    recognition rule and the gate, in both run modes.
    """

    def _recognised_as_loopback(self, ns):
        return [host for host in ("127.0.0.1", "localhost", "127.5.5.5") if ns["_is_loopback_host"](host)]

    def test_loopback_forms_are_recognised(self):
        ns = self.load_server(self.code_root, self._env())
        self.assertEqual(
            self._recognised_as_loopback(ns),
            ["127.0.0.1", "localhost", "127.5.5.5"],
        )

    def test_reachable_hosts_are_not_recognised(self):
        # 0.0.0.0 is what compose publishes; the empty string and a hostname are
        # neither loopback nor parseable as an address, so they must not be
        # caught by the fallback either.
        ns = self.load_server(self.code_root, self._env())
        for host in ("0.0.0.0", "10.0.0.7", "192.168.1.4", "example.ts.net", ""):
            with self.subTest(host=host):
                self.assertFalse(ns["_is_loopback_host"](host))

    def test_ipv6_loopback_is_not_recognised(self):
        # Deliberate: the module never binds v6 and the deployment publishes v4.
        # Pinned so the documented omission cannot drift unnoticed.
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
        # The debug-run default is loopback; refusing it would break the IDE path.
        ns = self.load_server(self.code_root, self._env())
        self.assertFalse(ns["CONTAINER_BUILD"])
        self.assertEqual(ns["BIND_HOST"], "127.0.0.1")
        ns["_assert_bind_host"](ns["BIND_HOST"])


class TestRefusalsEscapeTheExceptionWrapper(_TopologyFixture):
    """main() is wrapped in ``except Exception``; the refusals must not be.

    SystemExit is a BaseException, so it passes through the wrapper untouched.
    If it were caught, the wrapper would print a traceback and call
    sys.exit(1) — which surfaces as SystemExit with an integer code. Asserting
    on the code type distinguishes the two outcomes; both would look identical
    from the exit status alone.
    """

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
        # Projects root is a directory, so the is-dir check passes and the
        # asset canary is what refuses — the last guard before the server is
        # constructed.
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
        # Topology is valid, so the bind-host gate is what refuses. Reached
        # through main() rather than the helper alone: the item requires the
        # check to run before anything is bound or served.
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


if __name__ == "__main__":
    unittest.main()