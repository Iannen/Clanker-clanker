import unittest

from backend.asset_ingestion.assistant_message_parser import (
    Create,
    Delete,
    DocEdit,
    ParseResult,
    SectionEdit,
    Show,
    ToolCalls,
    UnclosedTagError,
    Update,
)


def _envelope(*children) -> str:
    """Assemble a tool_calls envelope the way the output templates do.

    num_calls is the number of node children; plain strings carry prose and are not
    calls.
    """
    calls = [child for child in children if not isinstance(child, str)]
    return ToolCalls(list(children), num_calls=str(len(calls))).reassemble()


class TestReassembleFidelity(unittest.TestCase):

    # Each case is the parts — prose strings and nodes — a well-formed assistant
    # message holds, and the envelope count the parser must find in them.
    CASES = [
        (["prose", _envelope("prose"), "prose"], 1),
        (["prose", _envelope(Create(['print("hi")'], path="hello.py")), "prose"], 1),
        (["start", _envelope(Update(["v2"], path="a.py")), "mid",
          _envelope(Delete(path="old.py")), "end"], 2),
        (["before", _envelope(), "after"], 1),
        (["just plain prose with no tags"], 0),
        ([_envelope(Show(path="readme.md"), DocEdit(["edit body"], doc_name="spec"))], 1),
        ([_envelope(SectionEdit(["edit body"], doc_name="spec", section_header="header"))], 1),
        ([_envelope(Create([], path="empty.txt"))], 1),
    ]

    def test_round_trip_preserves_input(self):
        for parts, expected_envelopes in self.CASES:
            raw = "".join(parts)
            with self.subTest(case=raw):
                tree = ParseResult.from_text(raw)
                self.assertEqual(tree.reassemble(), raw)
                self.assertEqual(tree.errs, [])
                self.assertEqual(len(tree.get(ToolCalls)), expected_envelopes)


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

    def test_section_edit_slot_mismatch_yields_single_unclosed_error(self):
        raw = '<tool_calls num_calls="1"><section_edit doc_name="a.py" section_header="b">body</section_edit doc_name="a.py" section_header="c"></tool_calls num_calls="1">'
        tree = ParseResult.from_text(raw)

        self.assertEqual(len(tree.errs), 1)
        self.assertIsInstance(tree.errs[0], UnclosedTagError)
        self.assertEqual(tree.get(SectionEdit), [])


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