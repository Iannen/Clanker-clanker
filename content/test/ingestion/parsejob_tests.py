import unittest

from backend.asset_ingestion.parsejob import ParseJob, ToolCallBlock


OPEN_TAG = ToolCallBlock.OPEN
CLOSE_TAG = ToolCallBlock.CLOSE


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
        "This is some prose, which will attach to parsejob with below failed tcb declaration",
        OPEN_TAG,
        "</tcb_badclose>",
    ]) + "\n"


class TestParseJob(unittest.TestCase):

    def test_well_formed(self):
        sample = _well_formed()
        result = ParseJob.parse(sample)

        self.assertEqual(len(result.toolcalls), 1)
        self.assertFalse(result.has_errors)
        self.assertEqual(result.unterminated, [])

        self.assertEqual(result.toolcalls[0].prose, "intro prose\n")
        self.assertEqual(result.toolcalls[0].content, "\nonly content\n")

        self.assertEqual(result.prose, "\ntrailing prose, nothing follows it\n")

    def test_unterminated(self):
        sample = _unterminated()
        result = ParseJob.parse(sample)

        self.assertEqual(len(result.toolcalls), 2)
        self.assertTrue(result.has_errors)
        self.assertEqual(len(result.unterminated), 1)
        self.assertTrue(sample[result.unterminated[0]:].startswith(OPEN_TAG))

        self.assertEqual(
            result.toolcalls[0].prose,
            "This prose should attach to first tcb as its prose\n",
        )
        self.assertEqual(result.toolcalls[0].content, "\nfirst tcb content.\n")

        self.assertEqual(result.toolcalls[1].prose, "\nProse which attaches to tcb2\n")
        self.assertEqual(result.toolcalls[1].content, "\ntcb2 content\n")

        self.assertEqual(
            result.prose,
            "\nThis is some prose, which will attach to parsejob with "
            "below failed tcb declaration\n"
            "<tcb>\n</tcb_badclose>\n",
        )