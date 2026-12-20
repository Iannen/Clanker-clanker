"""Behavioural coverage for the shipped disk adapter.

Covers the two things the backlog landed without a test: the delete_file prune
boundary (item C) and token resolution against the injected roots (items A and
B). The adapter is built against real temporary directories rather than a
stub — the behaviour under test is filesystem pruning, which an in-memory
double cannot exercise.
"""

import tempfile
import unittest
from pathlib import Path

from backend.adapters.disk_adapter import LinuxDiskAdapter
from backend.core import PathTokens
from backend.core.engine_deps import InvalidPathToken, NoSuchFile


class TestLinuxDiskAdapter(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()

        self.asset_root = root / "asset"
        self.projects_root = root / "repos"
        self.asset_root.mkdir(parents=True)
        self.projects_root.mkdir(parents=True)

        self.adapter = LinuxDiskAdapter(
            asset_root=self.asset_root,
            projects_root=self.projects_root,
        )

    def _write(self, tokenized_path: str, content: str = "x") -> Path:
        self.adapter.write_file(tokenized_path, content)
        return self._resolve(tokenized_path)

    def _resolve(self, tokenized_path: str) -> Path:
        return self.adapter._resolve_tokenized_path(tokenized_path)

    # ── token resolution ───────────────────────────────────────────────

    def test_alib_token_resolves_under_the_asset_root(self):
        target = self._resolve(PathTokens.ALIB + "/content/a_lib/shared-assets/config-fragments/system_cfg.yaml")
        self.assertEqual(target, self.asset_root / "content/a_lib/shared-assets/config-fragments/system_cfg.yaml")
        self.assertTrue(target.is_relative_to(self.asset_root))

    def test_projects_token_resolves_under_the_projects_root(self):
        target = self._resolve(PathTokens.PROJECTS + "/repo/src/foo.py")
        self.assertEqual(target, self.projects_root / "repo/src/foo.py")
        self.assertTrue(target.is_relative_to(self.projects_root))

    def test_each_token_resolves_to_its_own_root(self):
        self._write(PathTokens.ALIB + "/only-in-asset.txt", "asset")
        self._write(PathTokens.PROJECTS + "/repo/only-in-projects.txt", "projects")

        self.assertEqual((self.asset_root / "only-in-asset.txt").read_text(encoding="utf-8"), "asset")
        self.assertEqual(
            (self.projects_root / "repo/only-in-projects.txt").read_text(encoding="utf-8"),
            "projects",
        )
        self.assertFalse((self.asset_root / "only-in-projects.txt").exists())
        self.assertFalse((self.projects_root / "only-in-asset.txt").exists())

    def test_unrecognized_token_raises_invalid_path_token(self):
        with self.assertRaises(InvalidPathToken):
            self._resolve("<NOPE>/repo/foo.py")

    # ── prune boundary: project paths ──────────────────────────────────

    def test_deleting_last_nested_file_prunes_intermediates_but_keeps_repo(self):
        nested = self._write(PathTokens.PROJECTS + "/repo/a/b/c.py")

        self.adapter.delete_file(PathTokens.PROJECTS + "/repo/a/b/c.py")

        self.assertFalse(nested.exists())
        self.assertFalse((self.projects_root / "repo/a/b").exists())
        self.assertFalse((self.projects_root / "repo/a").exists())
        # The repo itself is the boundary and must survive.
        self.assertTrue((self.projects_root / "repo").is_dir())

    def test_deleting_file_directly_in_repo_root_removes_no_directory(self):
        self._write(PathTokens.PROJECTS + "/repo/top.py")

        self.adapter.delete_file(PathTokens.PROJECTS + "/repo/top.py")

        self.assertTrue((self.projects_root / "repo").is_dir())
        self.assertFalse((self.projects_root / "repo/top.py").exists())

    def test_prune_stops_at_the_first_non_empty_parent(self):
        self._write(PathTokens.PROJECTS + "/repo/a/b/keep.py")
        self._write(PathTokens.PROJECTS + "/repo/a/b/deep/drop.py")

        self.adapter.delete_file(PathTokens.PROJECTS + "/repo/a/b/deep/drop.py")

        self.assertFalse((self.projects_root / "repo/a/b/deep").exists())
        self.assertTrue((self.projects_root / "repo/a/b/keep.py").is_file())
        self.assertTrue((self.projects_root / "repo").is_dir())

    def test_prune_base_for_a_project_path_is_the_repository_directory(self):
        base = self.adapter._prune_base(
            self.projects_root / "repo/a/b/c.py",
            PathTokens.PROJECTS + "/repo/a/b/c.py",
        )
        self.assertEqual(base, self.projects_root / "repo")

    def test_prune_base_is_none_for_a_file_directly_under_the_projects_root(self):
        self.assertIsNone(
            self.adapter._prune_base(
                self.projects_root / "top.py",
                PathTokens.PROJECTS + "/top.py",
            )
        )

    def test_prune_base_is_none_when_the_path_is_outside_the_projects_root(self):
        # Reachable only by calling the boundary rule directly: every <PROJECTS>
        # token resolves under project_dir by construction, so delete_file cannot
        # hand it a path from elsewhere. The rule is named and tested here so the
        # None branch cannot silently lose its meaning.
        outside = self.projects_root.parent / "elsewhere" / "foo.py"
        self.assertIsNone(self.adapter._prune_base(outside, PathTokens.PROJECTS + "/foo.py"))

    def test_deleting_a_missing_file_raises_and_prunes_nothing(self):
        with self.assertRaises(NoSuchFile):
            self.adapter.delete_file(PathTokens.PROJECTS + "/repo/absent.py")
        self.assertTrue((self.projects_root).is_dir())

    # ── prune boundary: asset paths ────────────────────────────────────

    def test_pruning_in_the_asset_root_retains_the_asset_root(self):
        nested_dir = self.asset_root / "content/a_lib/shared-assets/layouts"
        nested_dir.mkdir(parents=True)
        (nested_dir / "btn_active.layout").write_text("<layout/>", encoding="utf-8")

        self.adapter.delete_file(
            PathTokens.ALIB + "/content/a_lib/shared-assets/layouts/btn_active.layout"
        )

        self.assertFalse((nested_dir / "btn_active.layout").exists())
        self.assertFalse(nested_dir.exists())
        self.assertFalse((self.asset_root / "content/a_lib/shared-assets").exists())
        self.assertFalse((self.asset_root / "content/a_lib").exists())
        self.assertTrue(self.asset_root.is_dir())

    def test_prune_base_for_an_asset_path_is_the_asset_root(self):
        base = self.adapter._prune_base(
            self.asset_root / "content/a_lib/x.layout",
            PathTokens.ALIB + "/content/a_lib/x.layout",
        )
        self.assertEqual(base, self.asset_root)


if __name__ == "__main__":
    unittest.main()