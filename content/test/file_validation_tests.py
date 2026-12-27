import sys
import unittest
from pathlib import Path
from typing import Iterator

_CONTENT_ROOT = Path(__file__).resolve().parent.parent
_REPO_ROOT = _CONTENT_ROOT.parent
if str(_CONTENT_ROOT) not in sys.path:
    sys.path.insert(0, str(_CONTENT_ROOT))

from backend.asset_ingestion import assistant_message_parser as mod


class TestCallHygiene(unittest.TestCase):
    """No file anywhere in the repository may contain a matchable envelope.

    The walk starts at the repository root, not at content/, because any file in
    the repo — source, docs, config, or test — is re-fed to the model and therefore
    subject to the failure mode. The parser scans every assistant message for
    envelopes built from ToolCalls' OPEN and CLOSE prefixes, so a literal in any
    scanned file is either re-fed as an unclosed envelope or re-parsed as a node.
    Both cases are reported: an unclosed envelope appends an error and yields no
    node, while a completed envelope with an unclosed child yields a node plus that
    child's error. Neither check alone covers both.

    Only .git is excluded, by name. Its objects are large, fail to decode, and
    contribute nothing. This is deliberately not generalised to leading-dot
    directories: .clanker/ is hidden and produced a real finding, so a dot rule
    would discard it.
    """

    _SKIP_SUFFIXES = {".pyc", ".pyo", ".so", ".pyd", ".dll", ".exe", ".png", ".jpg", ".ico"}
    _SKIP_DIR_NAMES = {".git"}

    @staticmethod
    def _iter_files(root: Path) -> Iterator[Path]:
        """Walk `root`, pruning skipped directory names instead of descending."""
        stack = [root]
        while stack:
            directory = stack.pop()
            try:
                entries = list(directory.iterdir())
            except OSError:
                continue
            for entry in entries:
                if entry.is_dir():
                    if entry.name not in TestCallHygiene._SKIP_DIR_NAMES:
                        stack.append(entry)
                elif entry.is_file():
                    yield entry

    def test_no_file_contains_a_matchable_envelopment_tag(self):
        root = _REPO_ROOT
        hits: list[str] = []

        for path in sorted(self._iter_files(root)):
            if path.suffix.lower() in self._SKIP_SUFFIXES:
                continue

            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue

            res = mod.ParseResult.from_text(text)
            if res.errs or res.get(mod.ToolCalls):
                rel = path.relative_to(root)
                detail = []
                if res.errs:
                    detail.append(f"{len(res.errs)} unclosed envelope error(s)")
                nodes = res.get(mod.ToolCalls)
                if nodes:
                    detail.append(f"{len(nodes)} parsed envelope node(s)")
                hits.append(f"  - {rel}: {', '.join(detail)}")

        tag_desc = mod.ToolCalls.render_open_tag(1)
        self.assertEqual(
            hits,
            [],
            "Envelopment-tag hygiene violation: the following files contain the matchable "
            f"envelopment open tag ({tag_desc}) or an unclosed envelope. Build such tags at "
            "runtime via ToolCalls.render_open_tag / render_close_tag, or hyphenate the tag "
            "name in prose:\n" + "\n".join(hits)
        )


if __name__ == "__main__":
    unittest.main()