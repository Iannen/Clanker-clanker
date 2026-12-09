import unittest

from backend.render_pipeline.content_shaper import PromptContentShaper, SectionGeometryError
from backend.core import entities as e
from backend.asset_ingestion.assistant_message_parser import Create, ToolCalls

SECTION = "tail"


def _spec(**overrides) -> e.TruncationSpec:
    """A spec with every bound absent; a case overrides the one field it is about."""
    bounds = {"tail_lines": None, "from_line": None, "up_to": None, "section": SECTION}
    bounds.update(overrides)
    return e.TruncationSpec(**bounds)


class TestPromptContentShaper(unittest.TestCase):

    # (label, spec, content, head, middle, tail)
    SPLIT_CASES = [
        ("no spec", None, "a\nb\nc", "", "a\nb\nc\n", ""),
        ("no spec, empty content", None, "", "", "", ""),
        ("no bounds", _spec(), "a\nb\nc", "", "a\nb\nc\n", ""),
        ("from_line only", _spec(from_line=r"^b"), "a\nb\nc", "a\nb\n", "c\n", ""),
        ("up_to only", _spec(up_to=r"^b"), "a\nb\nc", "", "a\n", "b\nc\n"),
        ("both markers", _spec(from_line=r"^b", up_to=r"^d"), "a\nb\nc\nd\ne", "a\nb\n", "c\n", "d\ne\n"),
        ("tail_lines truncates", _spec(tail_lines=1), "a\nb\nc", "a\nb\n", "**truncated**\nc\n", ""),
        ("tail_lines discards nothing", _spec(tail_lines=3), "a\nb\nc", "", "a\nb\nc\n", ""),
        ("tail_lines zero", _spec(tail_lines=0), "a\nb", "a\nb\n", "**truncated**\n", ""),
        ("empty middle", _spec(from_line=r"^b", up_to=r"^c"), "a\nb\nc", "a\nb\n", "", "c\n"),
        ("marker on last line", _spec(up_to=r"^c"), "a\nb\nc", "", "a\nb\n", "c\n"),
        ("up_to immediately after from_line", _spec(from_line=r"^b", up_to=r"^c"), "a\nb\nc\nd", "a\nb\n", "", "c\nd\n"),
        ("invalid regex is no match", _spec(from_line="[", up_to="["), "a\nb", "", "a\nb\n", ""),
        ("negative tail_lines is no truncation", _spec(tail_lines=-1), "a\nb\nc", "", "a\nb\nc\n", ""),
    ]

    # (label, spec, content, expected region)
    SECTION_CASES = [
        ("region between markers", _spec(from_line=r"^b", up_to=r"^d"), "a\nb\nc\nd\ne", "c\n"),
        ("boundary lines excluded", _spec(from_line=r"^a", up_to=r"^d"), "a\nb\nc\nd", "b\nc\n"),
        ("tail_lines trims region", _spec(tail_lines=2), "a\nb\nc\nd", "c\nd"),
    ]

    def setUp(self):
        self.shaper = PromptContentShaper()

    def test_split(self):
        for label, spec, content, head, middle, tail in self.SPLIT_CASES:
            with self.subTest(case=label):
                self.assertEqual(self.shaper.split(content, spec), (head, middle, tail))

    def test_section_offsets(self):
        for label, spec, content, expected in self.SECTION_CASES:
            with self.subTest(case=label):
                start, end = self.shaper.section_offsets(content, spec)
                self.assertEqual(content[start:end], expected)

    def test_process_returns_middle_stripped(self):
        content = "line1\nline2\nline3\nline4"
        spec = e.TruncationSpec(tail_lines=2, from_line=None, up_to=None, section=SECTION)
        file = e.File(name="test.output-template", truncation_spec=spec)
        result = self.shaper.process(content, file)
        self.assertEqual(result, "**truncated**\nline3\nline4")

    def test_process_non_template_passes_through(self):
        content = "hello §llul§ world"
        file = e.File(name="README.md", truncation_spec=None)
        result = self.shaper.process(content, file)
        self.assertEqual(result, "hello §llul§ world")

    def test_process_none_file(self):
        result = self.shaper.process("plain text §llul§", None)
        self.assertEqual(result, "plain text §llul§")

    def test_process_evaluates_template_expression(self):
        expression = 'ToolCalls([Create(["x = 1"], path="a.py")])'
        file = e.File(name="prompt.output-template", truncation_spec=None)
        result = self.shaper.process(expression, file)
        expected = ToolCalls([Create(["x = 1"], path="a.py")]).reassemble_formatted()
        self.assertEqual(result, expected)

    def test_process_template_eval_failure_returns_raw_content(self):
        content = '§file, open, x§\nParseResult('
        file = e.File(name="prompt.output-template", truncation_spec=None)
        result = self.shaper.process(content, file)
        self.assertEqual(result, content)

    def test_section_offsets_rejects_unbounded_spec(self):
        spec = e.TruncationSpec(tail_lines=None, from_line=None, up_to=None, section=SECTION)
        with self.assertRaises(SectionGeometryError):
            self.shaper.section_offsets("a\nb", spec)

    def test_section_offsets_rejects_negative_tail_lines_as_unbounded(self):
        spec = e.TruncationSpec(tail_lines=-1, from_line=None, up_to=None, section=SECTION)
        with self.assertRaises(SectionGeometryError):
            self.shaper.section_offsets("a\nb", spec)

    def test_section_offsets_rejects_unfound_from_line(self):
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^zzz", up_to=None, section=SECTION)
        with self.assertRaises(SectionGeometryError):
            self.shaper.section_offsets("a\nb", spec)

    def test_section_offsets_rejects_invalid_regex(self):
        spec = e.TruncationSpec(tail_lines=None, from_line="[", up_to=None, section=SECTION)
        with self.assertRaises(SectionGeometryError):
            self.shaper.section_offsets("a\nb", spec)