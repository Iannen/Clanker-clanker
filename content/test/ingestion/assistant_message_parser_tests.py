import unittest

from backend.asset_ingestion.assistant_message_parser import (
    Create,
    ParseResult,
    ToolCalls,
    UnclosedTagError,
)


class TestReassembleFidelity(unittest.TestCase):

    CASES = [
        'prose<tool_calls num_calls="0">prose</tool_calls num_calls="0">prose',
        'prose<tool_calls num_calls="1">prose<create path="hello.py">print("hi")</create path="hello.py"></tool_calls num_calls="1">prose',
        'start<tool_calls num_calls="1"><update path="a.py">v2</update path="a.py"></tool_calls num_calls="1">mid<tool_calls num_calls="1"><delete path="old.py"/></tool_calls num_calls="1">end',
        'before<tool_calls num_calls="0"></tool_calls num_calls="0">after',
        "just plain prose with no tags",
        '<tool_calls num_calls="2"><show path="readme.md"/><document_edit name="spec">edit body</document_edit name="spec"></tool_calls num_calls="2">',
        '<tool_calls num_calls="1"><create path="empty.txt"></create path="empty.txt"></tool_calls num_calls="1">',
    ]

    EXPECTED_ENVELOPES = [1, 1, 2, 1, 0, 1, 1]

    def test_round_trip_preserves_input(self):
        for case, expected_envelopes in zip(self.CASES, self.EXPECTED_ENVELOPES):
            with self.subTest(case=case):
                parser = ParseResult.from_text(case)
                self.assertEqual(parser.reassemble(), case)
                self.assertEqual(parser.errs, [])
                self.assertEqual(len(parser.get(ToolCalls)), expected_envelopes)


class TestSlotAwareClosers(unittest.TestCase):

    def test_literal_bare_closer_does_not_close_body_early(self):
        raw = '<tool_calls num_calls="1"><create path="a.py">literal </create> text</create path="a.py"></tool_calls num_calls="1">'
        tree = ParseResult.from_text(raw)
        self.assertEqual(tree.errs, [])
        self.assertEqual(tree.reassemble(), raw)
        self.assertEqual(len(tree.get(ToolCalls)), 1)

        creates = tree.get(Create)
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0].children, ["literal </create> text"])

    def test_slot_mismatch_yields_single_unclosed_error(self):
        raw = '<tool_calls num_calls="1"><create path="a.py">body</create path="b.py"></tool_calls num_calls="1">'
        tree = ParseResult.from_text(raw)

        self.assertEqual(len(tree.errs), 1)
        self.assertIsInstance(tree.errs[0], UnclosedTagError)
        self.assertEqual(tree.get(Create), [])


class TestInstantiation(unittest.TestCase):

    def test_slot_kwargs_build_children_and_attrs(self):
        node = Create(["    def f():\n        return 1\n"], path="mod.py")

        self.assertEqual(node.path, "mod.py")
        self.assertEqual(node.errs, [])
        self.assertEqual(
            node.reassemble(),
            '<create path="mod.py">    def f():\n        return 1\n</create path="mod.py">',
        )

    def test_conflicting_tag_attrs_and_slots_raise(self):
        with self.assertRaises(ValueError):
            Create(tag_attrs=("a.py",), path="b.py")


class TestPersistenceCleaning(unittest.TestCase):

    CASES = [
        ("\n\n  '''infostring\n    def f():\n        return 1\n  '''\n\n", "    def f():\n        return 1"),
        ("\n'''\ndef g():\n    pass\n'''\n", "def g():\n    pass"),
        ("'''infostring\ncontent\n'''", "content"),
    ]

    def test_to_persist_cleans_without_mutating_reassemble(self):
        for raw, expected in self.CASES:
            with self.subTest(raw=raw):
                node = Create([raw], path="mod.py")
                self.assertEqual(node.to_persist(), expected)
                self.assertEqual(
                    node.reassemble(),
                    f'<create path="mod.py">{raw}</create path="mod.py">',
                )


class TestPresentationFormatting(unittest.TestCase):

    def test_formatted_collapses_newlines_without_mutating_reassemble(self):
        raw = 'hello\n\n\n\n<tool_calls num_calls="0"></tool_calls num_calls="0">\n\n\nworld'
        tree = ParseResult.from_text(raw)

        self.assertEqual(
            tree.reassemble_formatted(),
            'hello\n\n<tool_calls num_calls="0"></tool_calls num_calls="0">\n\nworld',
        )
        self.assertEqual(tree.reassemble(), raw)


if __name__ == "__main__":
    unittest.main()