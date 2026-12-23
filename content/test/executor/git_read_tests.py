"""Read-side tests for GitCliReader against real repositories.

Each test builds throwaway repositories with tempfile plus `git init`, so the
assertions exercise genuine porcelain output rather than a stubbed subprocess.

A green suite here says nothing about the container image: the tests run
against the host git. That is why the Dockerfile change ships with the
implementation.

Refs passed to the reader are branch names or SHAs. '~' and '^' are outside the
permitted pattern in git_ops.py by design, so the tests that need a relative
commit capture the SHA with rev-parse instead of spelling out rev-syntax.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.core import engine_deps as d
from backend.executor.git_ops import GitCliReader

GIT = shutil.which("git")


class RepoBuilder:
    """Minimal driver for a real repository under test."""

    def __init__(self, root: Path):
        self.root = root
        self.git("init", "-q")
        # `git init -b` needs git >= 2.28 and is still subject to the operator's
        # init.defaultBranch. symbolic-ref names the branch unconditionally.
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.autocrlf", "false")

    def git(self, *args: str, expect_fail: bool = False) -> subprocess.CompletedProcess:
        process = subprocess.run(
            [GIT, *args],
            cwd=str(self.root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if not expect_fail and process.returncode != 0:
            raise AssertionError(
                f"git {' '.join(args)} failed ({process.returncode}): {process.stderr.strip()}"
            )
        return process

    def reader(self) -> GitCliReader:
        return GitCliReader(self.root)

    def sha(self, ref: str) -> str:
        """Resolve a ref to a SHA the reader will accept.

        Test-side setup is allowed to use rev-syntax; the reader is not, and a
        SHA satisfies the permitted pattern.
        """
        return self.git("rev-parse", ref).stdout.strip()

    def write(self, rel_path: str, content: str) -> Path:
        target = self.root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def commit(self, rel_path: str, content: str, message: str) -> None:
        self.write(rel_path, content)
        self.git("add", "--", rel_path)
        self.git("commit", "-q", "-m", message)

    def commit_empty(self, message: str) -> None:
        self.git("commit", "-q", "--allow-empty", "-m", message)

    def branch(self, name: str) -> None:
        # `git checkout -b` leaves HEAD on the new branch, so callers that want
        # to keep working on the previous branch must check it out again.
        self.git("checkout", "-q", "-b", name)

    def checkout(self, ref: str) -> None:
        self.git("checkout", "-q", ref)


class GitCliReaderTests(unittest.TestCase):
    @unittest.skipUnless(GIT, "git is not available on PATH")
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp_root = Path(tmp.name).resolve()
        self.repo_root = self.tmp_root / "repo"
        self.repo_root.mkdir(parents=True, exist_ok=True)

    def builder(self) -> RepoBuilder:
        return RepoBuilder(self.repo_root)

    @staticmethod
    def _merge_tree_supported() -> bool:
        process = subprocess.run(
            [GIT, "--version"], capture_output=True, text=True, check=True
        )
        import re as _re

        match = _re.search(r"(\d+)\.(\d+)", process.stdout)
        if match is None:
            return False
        major, minor = int(match.group(1)), int(match.group(2))
        return (major, minor) >= (2, 38)

    # ── empty repository ───────────────────────────────────────────────

    def test_empty_repo_status_is_coherent(self):
        repo = self.builder()
        repo.write("README.md", "# empty\n")

        status = repo.reader().status()

        # RepoBuilder names refs/heads/main with symbolic-ref, and an unborn
        # HEAD still names a branch, so this is no longer None.
        self.assertEqual(status.current_branch, "main")
        self.assertFalse(status.is_dirty)
        self.assertFalse(status.has_main)
        self.assertFalse(status.has_dev)
        self.assertIsNone(status.main_sha)
        self.assertIsNone(status.dev_sha)
        self.assertEqual(status.dev_ahead, 0)
        self.assertEqual(status.dev_behind, 0)
        self.assertEqual(status.changed_files, ())
        # A clankerized repository is entirely untracked templates, so this is
        # the most useful thing status can say before the first commit.
        self.assertEqual(status.untracked_files, ("README.md",))
        self.assertIsNone(status.in_progress_op)

    def test_empty_repo_on_non_default_branch_reports_its_name(self):
        repo = self.builder()
        repo.git("symbolic-ref", "HEAD", "refs/heads/dev")
        repo.write("README.md", "# empty\n")

        status = repo.reader().status()

        # symbolic-ref reads the ref rather than the object database, so the
        # branch name is available even though no commit exists. has_main stays
        # False because no ref lives under refs/heads/ yet.
        self.assertEqual(status.current_branch, "dev")
        self.assertFalse(status.has_main)
        self.assertFalse(status.has_dev)
        self.assertIsNone(status.main_sha)
        self.assertEqual(status.untracked_files, ("README.md",))

    def test_empty_repo_other_reads_degrade(self):
        repo = self.builder()
        reader = repo.reader()

        self.assertEqual(reader.list_branches(), ())
        self.assertTrue(reader.can_rebase("main", "dev").can_apply)

        merge = reader.can_merge("main", "dev")
        self.assertTrue(merge.can_apply)
        self.assertIsNotNone(merge.hint)
        self.assertEqual(merge.conflicting_files, ())
        self.assertEqual(merge.overlapping_files, ())

    def test_empty_repo_diff_reports_gitopserror(self):
        repo = self.builder()
        # An unresolvable ref is an error rather than a degraded value: the
        # caller asked for a specific comparison, so there is no honest
        # fallback to return.
        with self.assertRaises(d.GitOpsError):
            repo.reader().diff("main", "dev")

    def test_not_a_repository_raises(self):
        plain = self.tmp_root / "plain"
        plain.mkdir()
        (plain / "a.txt").write_text("x", encoding="utf-8")

        with self.assertRaises(d.GitOpsError):
            GitCliReader(plain).status()

    # ── branch state ───────────────────────────────────────────────────

    def test_detached_head_reports_no_branch(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")
        repo.branch("dev")
        repo.commit("b.txt", "two\n", "dev work")
        repo.checkout(repo.sha("HEAD"))

        status = repo.reader().status()

        self.assertIsNone(status.current_branch)
        self.assertTrue(status.has_main)
        self.assertTrue(status.has_dev)
        self.assertEqual(status.changed_files, ())

    def test_dirty_state(self):
        repo = self.builder()
        repo.commit("tracked.txt", "original\n", "base")
        repo.write("tracked.txt", "modified\n")
        repo.write("untracked.txt", "new\n")

        status = repo.reader().status()

        self.assertTrue(status.is_dirty)
        self.assertEqual(status.current_branch, "main")
        self.assertEqual(status.changed_files, ("tracked.txt",))
        self.assertEqual(status.untracked_files, ("untracked.txt",))

    def test_untracked_only_is_not_dirty(self):
        repo = self.builder()
        repo.commit("tracked.txt", "original\n", "base")
        repo.write("untracked.txt", "new\n")

        status = repo.reader().status()

        # Tracked changes drive is_dirty; untracked files are reported in their
        # own field so the two states stay distinguishable.
        self.assertFalse(status.is_dirty)
        self.assertEqual(status.changed_files, ())
        self.assertEqual(status.untracked_files, ("untracked.txt",))

    def test_ahead_behind_counts_against_real_branches(self):
        repo = self.builder()
        repo.commit("shared.txt", "base\n", "base")
        repo.branch("dev")
        repo.commit("dev.txt", "dev\n", "dev work")
        repo.checkout("main")
        repo.commit("main.txt", "main\n", "main work")

        status = repo.reader().status()

        self.assertTrue(status.has_main)
        self.assertTrue(status.has_dev)
        self.assertIsNotNone(status.main_sha)
        self.assertIsNotNone(status.dev_sha)
        self.assertEqual(status.dev_ahead, 1)
        self.assertEqual(status.dev_behind, 1)

    def test_missing_refs_report_absent_with_zero_counts(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")

        status = repo.reader().status()

        self.assertTrue(status.has_main)
        self.assertFalse(status.has_dev)
        self.assertIsNone(status.dev_sha)
        self.assertEqual(status.dev_ahead, 0)
        self.assertEqual(status.dev_behind, 0)

    def test_list_branches_and_prefix_filter(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")
        repo.branch("feature/one")
        repo.commit("b.txt", "two\n", "feature work")
        repo.branch("feature/two")
        repo.checkout("main")

        names = repo.reader().list_branches()
        self.assertEqual(names, ("feature/one", "feature/two", "main"))
        self.assertEqual(repo.reader().list_branches(prefix="feature/"), ("feature/one", "feature/two"))

    # ── porcelain parsing ──────────────────────────────────────────────

    def test_non_ascii_filenames_are_not_quoted(self):
        repo = self.builder()
        repo.commit("ascii.txt", "base\n", "base")
        repo.commit("café_日本語.txt", "content\n", "non-ascii")

        reader = repo.reader()
        self.assertEqual(reader.status().changed_files, ())

        repo.write("café_日本語.txt", "changed\n")
        repo.write("ünrelated.txt", "new\n")
        status = reader.status()

        self.assertEqual(status.changed_files, ("café_日本語.txt",))
        self.assertEqual(status.untracked_files, ("ünrelated.txt",))

    # ── ref rejection ──────────────────────────────────────────────────

    def test_bad_refs_are_rejected(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")
        reader = repo.reader()

        for ref in ("has space", "HEAD~1", "HEAD^2", ":path", "ref;rm -rf /", "", "   "):
            with self.subTest(ref=ref):
                with self.assertRaises(d.GitOpsError):
                    reader.diff(ref, "main")

    def test_leading_dash_refs_are_rejected(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")
        reader = repo.reader()

        for ref in ("-main", "--upload-pack=touch /tmp/pwned", "--help"):
            with self.subTest(ref=ref):
                with self.assertRaises(d.GitOpsError):
                    reader.diff(ref, "main")

    def test_invalid_refs_are_rejected_before_any_subprocess_call(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")
        reader = repo.reader()

        with mock.patch.object(
            GitCliReader, "_run", side_effect=AssertionError("subprocess was reached")
        ):
            for ref in ("-main", "bad ref", "HEAD~1"):
                with self.subTest(ref=ref):
                    with self.assertRaises(d.GitOpsError):
                        reader.diff(ref, "main")

    def test_unresolvable_valid_ref_is_rejected(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")

        # Syntactically valid but does not name a commit.
        with self.assertRaises(d.GitOpsError):
            repo.reader().diff("no-such-ref", "main")

    # ── in-progress detection ──────────────────────────────────────────

    def test_in_progress_op_is_none_on_a_clean_repo(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")

        self.assertIsNone(repo.reader().status().in_progress_op)

    def test_in_progress_op_detects_an_unfinished_merge(self):
        repo = self.builder()
        repo.commit("f.txt", "base\nmain\n", "base")
        repo.branch("dev")
        repo.commit("f.txt", "base\ndev\n", "dev work")
        repo.checkout("main")
        repo.commit("f.txt", "base\nmain again\n", "main work")

        merge = repo.git("merge", "dev", expect_fail=True)
        self.assertNotEqual(merge.returncode, 0)

        status = repo.reader().status()
        self.assertEqual(status.in_progress_op, "merge")
        self.assertIn("f.txt", status.changed_files)

    def test_worktree_git_dir_file_does_not_crash_detection(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")
        worktree_path = self.tmp_root / "linked"
        repo.git("worktree", "add", "-q", "-b", "linked", str(worktree_path))

        # A linked worktree stores a .git file rather than a directory.
        self.assertTrue((worktree_path / ".git").is_file())

        status = GitCliReader(worktree_path.resolve()).status()
        self.assertIsNone(status.in_progress_op)
        self.assertEqual(status.current_branch, "linked")
        self.assertEqual(status.changed_files, ())

    # ── diff ───────────────────────────────────────────────────────────

    def test_diff_reports_changed_files(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")
        repo.commit("b.txt", "two\n", "base")
        repo.write("a.txt", "changed\n")
        repo.git("add", "--", "a.txt")
        repo.git("commit", "-q", "-m", "change")

        # 'HEAD~1' is spelled out in setup, where the shell-free argv list makes
        # rev-syntax safe, but the reader only accepts what its pattern permits,
        # so the comparison is made between SHAs.
        base = repo.sha("HEAD~1")
        target = repo.sha("HEAD")

        report = repo.reader().diff(base, target)

        self.assertEqual(report.files, ("a.txt",))
        self.assertEqual(report.base, base)
        self.assertEqual(report.patch, None)

    def test_diff_includes_patch_on_request(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")
        repo.commit("b.txt", "two\n", "base")
        repo.write("a.txt", "changed\n")
        repo.git("add", "--", "a.txt")
        repo.git("commit", "-q", "-m", "change")

        base = repo.sha("HEAD~1")
        target = repo.sha("HEAD")

        report = repo.reader().diff(base, target, include_patch=True)

        self.assertIsNotNone(report.patch)
        self.assertIn("changed", report.patch)

    def test_diff_rejects_leading_dash_refs(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")

        with self.assertRaises(d.GitOpsError):
            repo.reader().diff("--help", "main")

    # ── can_merge ──────────────────────────────────────────────────────

    def _divergent(self) -> RepoBuilder:
        repo = self.builder()
        repo.commit("shared.txt", "v1\n", "base")
        repo.branch("dev")
        # branch() is `git checkout -b`, so HEAD is on dev here. The main-side
        # commit has to be preceded by an explicit checkout, or both sides land
        # on dev and the merge base equals dev, making the overlap empty.
        repo.checkout("main")
        repo.write("shared.txt", "v1-main\n")
        repo.git("add", "--", "shared.txt")
        repo.git("commit", "-q", "-m", "main side")
        repo.checkout("dev")
        repo.write("shared.txt", "v1-dev\n")
        repo.write("dev-only.txt", "dev\n")
        repo.git("add", "-A")
        repo.git("commit", "-q", "-m", "dev side")
        repo.checkout("main")
        return repo

    def test_can_merge_overlap_without_conflict_simulation(self):
        repo = self._divergent()

        with mock.patch.object(GitCliReader, "_merge_tree_supported", return_value=False):
            report = repo.reader().can_merge(child="dev", parent="main")

        self.assertTrue(report.can_apply)
        self.assertEqual(report.overlapping_files, ("shared.txt",))
        # Conflicts were not simulated, so the empty list must not be read as
        # "no conflicts".
        self.assertEqual(report.conflicting_files, ())
        self.assertIsNotNone(report.hint)

    @unittest.skipUnless(GIT, "git is not available on PATH")
    def test_can_merge_detects_conflicts_when_supported(self):
        if not self._merge_tree_supported():
            self.skipTest("merge-tree --write-tree requires git >= 2.38")

        repo = self._divergent()
        report = repo.reader().can_merge(child="dev", parent="main")

        self.assertEqual(report.overlapping_files, ("shared.txt",))
        self.assertIn("shared.txt", report.conflicting_files)

    def test_can_merge_degrades_on_unrelated_histories(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")
        # Multi-argument setup stays in git() calls, as every other step here
        # does; checkout takes a single ref.
        repo.git("checkout", "-q", "--orphan", "orphan")
        repo.git("rm", "-q", "--cached", "-r", ".")
        repo.write("z.txt", "z\n")
        repo.git("add", "--", "z.txt")
        repo.git("commit", "-q", "-m", "orphan")

        report = repo.reader().can_merge(child="orphan", parent="main")

        self.assertTrue(report.can_apply)
        self.assertEqual(report.conflicting_files, ())
        self.assertEqual(report.overlapping_files, ())
        self.assertIsNotNone(report.hint)

    def test_can_merge_degrades_on_unresolvable_refs(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")

        report = repo.reader().can_merge(child="no-such-ref", parent="main")

        self.assertTrue(report.can_apply)
        self.assertIsNotNone(report.hint)

    # ── can_rebase ─────────────────────────────────────────────────────

    def test_can_rebase_declines_with_a_hint(self):
        repo = self.builder()
        repo.commit("a.txt", "one\n", "base")
        repo.branch("dev")
        repo.commit("b.txt", "two\n", "dev work")

        report = repo.reader().can_rebase(child="dev", parent="main")

        self.assertTrue(report.can_apply)
        self.assertEqual(report.conflicting_files, ())
        self.assertEqual(report.overlapping_files, ())
        self.assertIsNotNone(report.hint)
        self.assertIn("rebase", report.hint)


if __name__ == "__main__":
    unittest.main()