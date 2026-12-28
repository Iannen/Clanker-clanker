import unittest

from backend.asset_ingestion.assistant_message_parser import (
    Create,
    Delete,
    DocEdit,
    GitBranches,
    GitCanMerge,
    GitCanRebase,
    GitDiff,
    GitReadNode,
    GitStatus,
    ParseResult,
    SectionEdit,
    Show,
    ToolCalls,
    UnclosedTagError,
    Update,
)

from stubs import _envelope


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
        (["read ", _envelope(GitStatus()), " read"], 1),
        ([_envelope(
            GitStatus(),
            GitBranches(prefix=""),
            GitDiff(base="main", target="dev", patch="false"),
            GitCanMerge(child="dev", parent="main"),
            GitCanRebase(child="dev", parent="main"),
        )], 1),
        ([_envelope(GitDiff(base="main", target="feature/x", patch="true")), " prose"], 1),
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


class TestGitReadTags(unittest.TestCase):
    """Parse and round-trip coverage for the read-side tags.

    The reader itself is exercised against real repositories in
    content/test/executor/git_read_tests.py; nothing here runs git.

    Every tag is parsed inside an envelope, because the root parser is root=True
    with transitions=[ToolCalls] and so only tries a transition from inside a
    tool_calls envelope. A bare tag at the top level matches nothing and never did;
    that is asserted explicitly below rather than left to pass by accident.
    """

    def test_tag_names(self):
        self.assertEqual(GitStatus.TAG, "git_status")
        self.assertEqual(GitBranches.TAG, "git_branches")
        self.assertEqual(GitDiff.TAG, "git_diff")
        self.assertEqual(GitCanMerge.TAG, "git_can_merge")
        self.assertEqual(GitCanRebase.TAG, "git_can_rebase")

    def test_git_read_node_is_not_itself_a_tag(self):
        # GitReadNode exists to share the result surface. If it acquired tag
        # attributes it would be matched in its own right and every read node
        # would be found twice.
        self.assertIsNone(GitReadNode.TAG)
        self.assertIsNone(GitReadNode.OPEN)
        self.assertIsNone(GitReadNode.CLOSE)
        self.assertIsNone(GitReadNode.SELF_CLOSING)

    def test_every_git_tag_subclasses_the_shared_surface(self):
        for cls in (GitStatus, GitBranches, GitDiff, GitCanMerge, GitCanRebase):
            with self.subTest(cls=cls.__name__):
                self.assertTrue(issubclass(cls, GitReadNode))
                self.assertIn(cls, ToolCalls.transitions)

    def test_self_closing_nodes_round_trip_standalone_and_in_an_envelope(self):
        nodes = [
            GitStatus(),
            GitBranches(prefix="feature/"),
            GitDiff(base="main", target="dev", patch="false"),
            GitCanMerge(child="dev", parent="main"),
            GitCanRebase(child="dev", parent="main"),
        ]
        for node in nodes:
            raw = node.reassemble()
            with self.subTest(tag=type(node).__name__):
                # A bare tag is not a call: no transition of the root parser matches
                # it, so it survives only as text. Asserting this is the coverage —
                # leaving it unasserted would mean asserting a shape nobody tests.
                bare = ParseResult.from_text(raw)
                self.assertEqual(bare.reassemble(), raw)
                self.assertEqual(bare.get(GitReadNode), [])

                wrapped_raw = _envelope("before ", node, " after")
                wrapped = ParseResult.from_text(wrapped_raw)
                self.assertEqual(wrapped.errs, [])
                self.assertEqual(wrapped.reassemble(), wrapped_raw)

                found = wrapped.get(GitReadNode)
                self.assertEqual(len(found), 1)
                self.assertIs(type(found[0]), type(node))

    def test_slots_bind_in_declaration_order(self):
        node = GitDiff(base="main", target="feature/x", patch="true")
        self.assertEqual(node.reassemble(), '<git_diff base="main" target="feature/x" patch="true"/>')

        tree = ParseResult.from_text(_envelope("prose ", node))
        self.assertEqual(tree.errs, [])
        got = tree.get(GitDiff)[0]
        self.assertEqual((got.base, got.target, got.patch), ("main", "feature/x", "true"))

    def test_empty_attribute_values_bind_rather_than_break_the_pattern(self):
        # Optionality is a value convention: an empty prefix lists every branch,
        # and an empty patch value is read as false. The non-greedy capture must
        # still resolve against an empty attribute.
        cases = [
            (GitBranches(prefix=""), '<git_branches prefix=""/>', GitBranches, "prefix", ""),
            (GitDiff(base="", target="", patch=""), '<git_diff base="" target="" patch=""/>',
             GitDiff, "patch", ""),
        ]
        for node, raw, cls, attr, expected in cases:
            with self.subTest(raw=raw):
                # The node's own rendering is the literal string under test.
                self.assertEqual(node.reassemble(), raw)

                tree = ParseResult.from_text(_envelope("prose ", node, " prose"))
                self.assertEqual(tree.errs, [])
                found = tree.get(cls)
                self.assertEqual(len(found), 1)
                self.assertEqual(getattr(found[0], attr), expected)

    def test_values_containing_a_slash_survive_capture(self):
        node = GitDiff(base="main", target="feature/a-b_c", patch="false")

        tree = ParseResult.from_text(_envelope("prose ", node, " prose"))
        self.assertEqual(tree.errs, [])
        self.assertEqual(tree.get(GitDiff)[0].target, "feature/a-b_c")

    def test_unquoted_git_tag_is_not_mistaken_for_a_call(self):
        raw = "prose about <git_status> and <show> without attributes"
        tree = ParseResult.from_text(raw)
        self.assertEqual(tree.reassemble(), raw)
        self.assertEqual(tree.get(GitReadNode), [])
        self.assertEqual(tree.get(Show), [])

    def test_read_node_result_surface_starts_empty(self):
        node = GitCanMerge(child="dev", parent="main")
        self.assertFalse(node.executed)
        self.assertIsNone(node.git_result)
        self.assertIsNone(node.error)
        self.assertIsNone(node.hint)
        self.assertFalse(node.busy)
        self.assertEqual(node.git_tool, "git_can_merge")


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


class TestStrayAngleBracketTerminates(unittest.TestCase):
    """The parser's walk must advance past text it cannot match.

    ``open_tag`` returning ``None`` for an unmatched opener meant ``parse``
    returned ``None`` rather than a ``NoMatch``, and ``None`` matches no arm of
    the caller's ``match`` statement — so ``idx`` never moved and the walk spun.
    Ordinary text reaches this: the executor's path comments, the render service's
    tag builders, and ``file_validation_tests`` feeding every repo file to the
    parser.

    What an unmatched opener yields depends on the declaration. The self-closing
    show tag declares no opener at all, so a non-self-closing one matches nothing,
    no transition opens, and the text is copied through as content — the walk
    advances and reports no error. That is the case below, not an ``Unclosed`` one.

    ``UnclosedTagError`` is what the root parser reports when the envelope itself
    never closes. Nesting does not produce one: a child's opener is closed out by
    the envelope's own ``EndToken`` before the child's closer is ever required, so
    the child survives as text inside the envelope. ``test_slot_mismatch_yields_
    single_unclosed_error`` above is the nesting case that does report, and it
    reports on slot mismatch rather than on absence of a closer.
    """

    def test_a_stray_angle_bracket_at_the_root_does_not_stall(self):
        raw = "a < b and <not a tag> here\n<PROJECTS>/alpha/src/a.py\n"
        tree = ParseResult.from_text(raw)
        self.assertEqual(tree.reassemble(), raw)
        self.assertEqual(tree.errs, [])
        self.assertEqual(tree.get(ToolCalls), [])

    def test_an_unmatched_self_closing_opener_inside_an_envelope_advances(self):
        open_tag = ToolCalls.render_open_tag(1)
        close_tag = ToolCalls.render_close_tag(1)
        raw = open_tag + "<show> prose</show>" + close_tag
        tree = ParseResult.from_text(raw)
        self.assertEqual(tree.reassemble(), raw)
        self.assertEqual(tree.get(Show), [])
        self.assertEqual(tree.errs, [])

    def test_an_envelope_that_never_closes_is_reported(self):
        raw = ToolCalls.render_open_tag(1) + "<show> prose"
        tree = ParseResult.from_text(raw)
        self.assertEqual(len(tree.errs), 1)
        self.assertIsInstance(tree.errs[0], UnclosedTagError)
        self.assertEqual(tree.get(Show), [])

    def test_a_self_closing_tag_that_mismatches_returns_no_match_not_none(self):
        self.assertEqual(Delete.open_tag("x = 1", 0), (None, 0))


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

    def test_git_node_rejects_unknown_slot(self):
        # The read tags declare their slots through the same machinery as the
        # write tags, so a misspelled slot is caught rather than silently dropped.
        with self.assertRaises(TypeError):
            GitCanMerge(child="dev", parents="main")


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