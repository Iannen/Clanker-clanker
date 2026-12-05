import unittest

from backend.asset_ingestion.parsejob import (
    CreateFile,
    ParseJob,
    Prose,
    ToolCallBlock,
)


OPEN_TAG = ToolCallBlock.open_tag()
CLOSE_TAG = ToolCallBlock.close_tag()


def _cf(path: str, content: str) -> str:
    return f"{CreateFile.open_tag(path)}{content}{CreateFile.close_tag(path)}"


def _well_formed() -> str:
    return "\n".join([
        "intro prose",
        OPEN_TAG,
        "only content",
        CLOSE_TAG,
        "trailing prose, nothing follows it",
    ]) + "\n"


def _unterminated() -> str:
    return "\n".join([
        "This prose should attach to first tcb as its prose",
        OPEN_TAG,
        "first tcb content.",
        CLOSE_TAG,
        "Prose which attaches to tcb2",
        OPEN_TAG,
        "tcb2 content",
        CLOSE_TAG,
        "This is some prose, which will attach to parsejob with below failed "
        "tcb declaration",
        OPEN_TAG,
        "</tcb_badclose>",
    ]) + "\n"


class TestParseJob(unittest.TestCase):

    def test_well_formed(self):
        sample = _well_formed()
        result = ParseJob.parse(sample)

        self.assertFalse(result.has_errors)
        self.assertEqual(result.unterminated, [])
        self.assertEqual(result.children, [
            Prose("intro prose\n"),
            ToolCallBlock(children=[Prose("\nonly content\n")]),
            Prose("\ntrailing prose, nothing follows it\n"),
        ])

    def test_unterminated(self):
        sample = _unterminated()
        result = ParseJob.parse(sample)

        self.assertTrue(result.has_errors)
        self.assertEqual(result.unterminated, [sample.rindex(OPEN_TAG)])
        for offset in result.unterminated:
            self.assertTrue(sample[offset:].startswith(OPEN_TAG))

        self.assertEqual(result.children, [
            Prose("This prose should attach to first tcb as its prose\n"),
            ToolCallBlock(children=[Prose("\nfirst tcb content.\n")]),
            Prose("\nProse which attaches to tcb2\n"),
            ToolCallBlock(children=[Prose("\ntcb2 content\n")]),
            Prose(
                "\nThis is some prose, which will attach to parsejob with "
                f"below failed tcb declaration\n{OPEN_TAG}\n</tcb_badclose>\n"
            ),
        ])

    def test_well_formed_cf_inside_tcb(self):
        sample = "\n".join([
            "before",
            OPEN_TAG,
            "head",
            _cf("a.txt", "file body"),
            "tail",
            CLOSE_TAG,
            "end",
        ]) + "\n"
        result = ParseJob.parse(sample)

        self.assertFalse(result.has_errors)
        self.assertEqual(result.children, [
            Prose("before\n"),
            ToolCallBlock(children=[
                Prose("\nhead\n"),
                CreateFile(path="a.txt", content="file body"),
                Prose("\ntail\n"),
            ]),
            Prose("\nend\n"),
        ])

    def test_unterminated_cf_implies_unterminated_tcb(self):
        sample = (
            OPEN_TAG + "head" + '<cf path="a.txt">'
            + "body" + CLOSE_TAG + "tail"
        )
        result = ParseJob.parse(sample)

        self.assertTrue(result.has_errors)
        self.assertEqual(result.unterminated, [0])
        self.assertEqual(result.children, [
            Prose(OPEN_TAG + "body" + CLOSE_TAG + "tail"),
        ])

    def test_malformed_cf_opener_falls_through_to_prose(self):
        body = 'a<cf>b<cf path=>c<cf path ="x">d'
        sample = OPEN_TAG + body + CLOSE_TAG
        result = ParseJob.parse(sample)

        self.assertFalse(result.has_errors)
        self.assertEqual(result.children, [
            Prose(""),
            ToolCallBlock(children=[Prose(body)]),
            Prose(""),
        ])

    def test_empty_path_extracts(self):
        sample = OPEN_TAG + 'head<cf path="">body</cf>tail' + CLOSE_TAG
        result = ParseJob.parse(sample)

        self.assertFalse(result.has_errors)
        self.assertEqual(result.children, [
            Prose(""),
            ToolCallBlock(children=[
                Prose("head"),
                CreateFile(path="", content="body"),
                Prose("tail"),
            ]),
            Prose(""),
        ])

    def test_bare_cf_at_parsejob_level_is_prose(self):
        sample = (
            'mention <cf path="a.txt">x</cf> and </cf> and '
            + OPEN_TAG + "ok" + CLOSE_TAG + " done"
        )
        result = ParseJob.parse(sample)

        self.assertFalse(result.has_errors)
        self.assertEqual(result.children, [
            Prose('mention <cf path="a.txt">x</cf> and </cf> and '),
            ToolCallBlock(children=[Prose("ok")]),
            Prose(" done"),
        ])

    def test_empty_prose_at_document_boundaries(self):
        result = ParseJob.parse(OPEN_TAG + "body" + CLOSE_TAG)

        self.assertEqual(result.children, [
            Prose(""),
            ToolCallBlock(children=[Prose("body")]),
            Prose(""),
        ])

    def test_prose_between_adjacent_blocks(self):
        result = ParseJob.parse(
            OPEN_TAG + "a" + CLOSE_TAG + OPEN_TAG + "b" + CLOSE_TAG
        )

        self.assertEqual(result.children, [
            Prose(""),
            ToolCallBlock(children=[Prose("a")]),
            Prose(""),
            ToolCallBlock(children=[Prose("b")]),
            Prose(""),
        ])

    def test_nested_tcb_opener_is_prose(self):
        result = ParseJob.parse(OPEN_TAG + "a" + OPEN_TAG + "b" + CLOSE_TAG)

        self.assertFalse(result.has_errors)
        self.assertEqual(result.children, [
            Prose(""),
            ToolCallBlock(children=[Prose("a" + OPEN_TAG + "b")]),
            Prose(""),
        ])