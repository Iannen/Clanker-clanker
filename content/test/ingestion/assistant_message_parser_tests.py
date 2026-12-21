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

    def test_render_helpers_agree_with_node_slot_values(self):
        """The render helpers take a bare count; a node passes slot values.

        reassemble hands build_pattern a tuple for OPEN and a dict for CLOSE. The
        helpers must land on the same two strings, or every call site built from a
        count drifts from the parser.
        """
        for count in (0, 1, 3):
            with self.subTest(count=count):
                node = ToolCalls([], num_calls=str(count))
                self.assertEqual(
                    ToolCalls.render_open_tag(count),
                    ToolCalls.build_pattern("OPEN", node.tag_attrs),
                )
                self.assertEqual(
                    ToolCalls.render_close_tag(count),
                    ToolCalls.build_pattern("CLOSE", node._slot_values_dict()),
                )

    def test_helper_built_envelope_parses_clean_and_round_trips(self):
        for count in (0, 1, 3):
            with self.subTest(count=count):
                # The node's own count matches its child count, so this covers a
                # consistent envelope rather than a bare tag.
                children = [Show(path=f"f{count}.py") for _ in range(count)]
                node = ToolCalls(children, num_calls=str(count))
                raw = (
                    f"prose{ToolCalls.render_open_tag(count)}"
                    f"{node.reassemble()}"
                    f"{ToolCalls.render_close_tag(count)}"
                )
                tree = ParseResult.from_text(raw)
                self.assertEqual(tree.errs, [])
                self.assertEqual(tree.reassemble(), raw)
                self.assertEqual(len(tree.get(ToolCalls)), 1)
                self.assertEqual(len(tree.get(Show)), count)


class TestSlotAwareClosers(unittest.TestCase):

    def test_literal_bare_closer_does_not_close_body_early(self):
        # The bare closer and the missing slot on it are the subject of the test,
        # so they stay literal; the envelopment halves come from the render helpers.
        open_tag = ToolCalls.render_open_tag(1)
        close_tag = ToolCalls.render_close_tag(1)
        raw = (
            open_tag
            + '<create path="a.py">literal </create> text</create path="a.py">'
            + close_tag
        )
        tree = ParseResult.from_text(raw)
        self.assertEqual(tree.errs, [])
        self.assertEqual(tree.reassemble(), raw)
        self.assertEqual(len(tree.get(ToolCalls)), 1)

        creates = tree.get(Create)
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0].children, ["literal </create> text"])

    def test_slot_mismatch_yields_single_unclosed_error(self):
        open_tag = ToolCalls.render_open_tag(1)
        close_tag = ToolCalls.render_close_tag(1)
        # The child's closer carries a different path than its opener.
        raw = open_tag + '<create path="a.py">body</create path="b.py">' + close_tag
        tree = ParseResult.from_text(raw)

        self.assertEqual(len(tree.errs), 1)
        self.assertIsInstance(tree.errs[0], UnclosedTagError)
        self.assertEqual(tree.get(Create), [])

    def test_section_edit_slot_mismatch_yields_single_unclosed_error(self):
        open_tag = ToolCalls.render_open_tag(1)
        close_tag = ToolCalls.render_close_tag(1)
        # The child's closer carries a different section header than its opener.
        raw = (
            open_tag
            + '<section_edit doc_name="a.py" section_header="b">body'
            + '</section_edit doc_name="a.py" section_header="c">'
            + close_tag
        )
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
        open_tag = ToolCalls.render_open_tag(0)
        close_tag = ToolCalls.render_close_tag(0)
        raw = f'hello\n\n\n\n{open_tag}{close_tag}\n\n\nworld'
        tree = ParseResult.from_text(raw)

        self.assertEqual(
            tree.reassemble_formatted(),
            f'hello\n\n{open_tag}{close_tag}\n\nworld',
        )
        self.assertEqual(tree.reassemble(), raw)


if __name__ == "__main__":
    unittest.main()