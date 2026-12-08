import unittest
from backend.render_pipeline.content_shaper import PromptContentShaper, SectionGeometryError
from backend.core import entities as e
from backend.asset_ingestion.assistant_message_parser import Create, ToolCalls

SECTION = "tail"


class TestPromptContentShaper(unittest.TestCase):

    def setUp(self):
        self.shaper = PromptContentShaper()

    def test_no_spec_returns_whole_content_as_middle(self):
        head, middle, tail = self.shaper.split("a\nb\nc", None)
        self.assertEqual(head, "")
        self.assertEqual(middle, "a\nb\nc\n")
        self.assertEqual(tail, "")

    def test_no_spec_empty_content(self):
        head, middle, tail = self.shaper.split("", None)
        self.assertEqual(head, "")
        self.assertEqual(middle, "")
        self.assertEqual(tail, "")

    def test_no_from_line_no_up_to(self):
        spec = e.TruncationSpec(tail_lines=None, from_line=None, up_to=None, section=SECTION)
        head, middle, tail = self.shaper.split("a\nb\nc", spec)
        self.assertEqual(head, "")
        self.assertEqual(middle, "a\nb\nc\n")
        self.assertEqual(tail, "")

    def test_from_line_only(self):
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^b", up_to=None, section=SECTION)
        head, middle, tail = self.shaper.split("a\nb\nc", spec)
        self.assertEqual(head, "a\nb\n")
        self.assertEqual(middle, "c\n")
        self.assertEqual(tail, "")

    def test_up_to_only(self):
        spec = e.TruncationSpec(tail_lines=None, from_line=None, up_to=r"^b", section=SECTION)
        head, middle, tail = self.shaper.split("a\nb\nc", spec)
        self.assertEqual(head, "")
        self.assertEqual(middle, "a\n")
        self.assertEqual(tail, "b\nc\n")

    def test_both_markers(self):
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^b", up_to=r"^d", section=SECTION)
        head, middle, tail = self.shaper.split("a\nb\nc\nd\ne", spec)
        self.assertEqual(head, "a\nb\n")
        self.assertEqual(middle, "c\n")
        self.assertEqual(tail, "d\ne\n")

    def test_tail_lines_truncation(self):
        spec = e.TruncationSpec(tail_lines=1, from_line=None, up_to=None, section=SECTION)
        head, middle, tail = self.shaper.split("a\nb\nc", spec)
        self.assertEqual(head, "a\nb\n")
        self.assertEqual(middle, "**truncated**\nc\n")
        self.assertEqual(tail, "")

    def test_tail_lines_no_discard(self):
        spec = e.TruncationSpec(tail_lines=3, from_line=None, up_to=None, section=SECTION)
        head, middle, tail = self.shaper.split("a\nb\nc", spec)
        self.assertEqual(head, "")
        self.assertEqual(middle, "a\nb\nc\n")
        self.assertEqual(tail, "")

    def test_tail_lines_zero(self):
        spec = e.TruncationSpec(tail_lines=0, from_line=None, up_to=None, section=SECTION)
        head, middle, tail = self.shaper.split("a\nb", spec)
        self.assertEqual(head, "a\nb\n")
        self.assertEqual(middle, "**truncated**\n")
        self.assertEqual(tail, "")

    def test_empty_middle(self):
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^b", up_to=r"^c", section=SECTION)
        head, middle, tail = self.shaper.split("a\nb\nc", spec)
        self.assertEqual(head, "a\nb\n")
        self.assertEqual(middle, "")
        self.assertEqual(tail, "c\n")

    def test_marker_on_last_line(self):
        spec = e.TruncationSpec(tail_lines=None, from_line=None, up_to=r"^c", section=SECTION)
        head, middle, tail = self.shaper.split("a\nb\nc", spec)
        self.assertEqual(head, "")
        self.assertEqual(middle, "a\nb\n")
        self.assertEqual(tail, "c\n")

    def test_up_to_immediately_after_from_line(self):
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^b", up_to=r"^c", section=SECTION)
        head, middle, tail = self.shaper.split("a\nb\nc\nd", spec)
        self.assertEqual(head, "a\nb\n")
        self.assertEqual(middle, "")
        self.assertEqual(tail, "c\nd\n")

    def test_invalid_regex_treated_as_no_match(self):
        spec = e.TruncationSpec(tail_lines=None, from_line="[", up_to="[", section=SECTION)
        head, middle, tail = self.shaper.split("a\nb", spec)
        self.assertEqual(head, "")
        self.assertEqual(middle, "a\nb\n")
        self.assertEqual(tail, "")

    def test_negative_tail_lines_treated_as_no_truncation(self):
        spec = e.TruncationSpec(tail_lines=-1, from_line=None, up_to=None, section=SECTION)
        head, middle, tail = self.shaper.split("a\nb\nc", spec)
        self.assertEqual(head, "")
        self.assertEqual(middle, "a\nb\nc\n")
        self.assertEqual(tail, "")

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

    def test_section_offsets_between_markers(self):
        content = "a\nb\nc\nd\ne"
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^b", up_to=r"^d", section=SECTION)
        start, end = self.shaper.section_offsets(content, spec)
        self.assertEqual(content[start:end], "c\n")

    def test_section_offsets_excludes_boundary_lines(self):
        content = "a\nb\nc\nd"
        spec = e.TruncationSpec(tail_lines=None, from_line=r"^a", up_to=r"^d", section=SECTION)
        start, end = self.shaper.section_offsets(content, spec)
        region = content[start:end]
        self.assertEqual(region, "b\nc\n")
        self.assertEqual(region[0], "b")
        self.assertEqual(region[-1], "\n")

    def test_section_offsets_tail_lines_trims_region(self):
        content = "a\nb\nc\nd"
        spec = e.TruncationSpec(tail_lines=2, from_line=None, up_to=None, section=SECTION)
        start, end = self.shaper.section_offsets(content, spec)
        self.assertEqual(content[start:end], "c\nd")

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