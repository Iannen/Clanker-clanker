import json
import re
import unittest

from backend.asset_ingestion.assistant_message_parser import ToolCalls
from backend.asset_ingestion.stream_monitor import StreamMonitor


def _make_sse_chunk(content):
    """Helper to create a chunk in SSE format with a string content delta."""
    data = {"choices": [{"delta": {"content": content}}]}
    return f"data: {json.dumps(data)}\n".encode("utf-8")


def _make_sse_chunk_list(content_parts):
    """Helper to create a chunk in SSE format with a list content delta."""
    data = {"choices": [{"delta": {"content": content_parts}}]}
    return f"data: {json.dumps(data)}\n".encode("utf-8")


class TestStreamMonitor(unittest.TestCase):
    def setUp(self):
        self.monitor = StreamMonitor()

    def test_standard_chunked_sse_parsing(self):
        # Verify handling of 'data: ' prefix
        self.monitor.process_chunk(_make_sse_chunk("Hello"))
        self.assertEqual(self.monitor.accumulated_text, "Hello")

        # Verify handling of [DONE] signal
        self.monitor.process_chunk(b"data: [DONE]\n")
        self.assertEqual(self.monitor.accumulated_text, "Hello")

        # Verify handling of JSON decode errors
        self.monitor.process_chunk(b"data: {invalid json}\n")
        self.assertEqual(self.monitor.accumulated_text, "Hello")

        # Verify handling of empty choices
        self.monitor.process_chunk(b'data: {"choices": []}\n')
        self.assertEqual(self.monitor.accumulated_text, "Hello")

        # Verify list content joining
        self.monitor.process_chunk(_make_sse_chunk_list([{"text": " "}, {"text": "World"}]))
        self.assertEqual(self.monitor.accumulated_text, "Hello World")

    def test_single_chunk_envelope_detection(self):
        monitor = StreamMonitor()
        open_tag = ToolCalls.render_open_tag(1)
        close_tag = ToolCalls.render_close_tag(1)
        text = f"{open_tag}content{close_tag}"

        detected = monitor.process_chunk(_make_sse_chunk(text))
        self.assertTrue(detected)
        self.assertEqual(monitor.detected_tags, (open_tag, close_tag))

    def test_multi_chunk_envelope_detection(self):
        # Case: tags are split across multiple chunks
        monitor = StreamMonitor()
        open_tag = ToolCalls.render_open_tag(1)
        close_tag = ToolCalls.render_close_tag(1)

        # Chunks 1-3: everything up to the tail of the closing tag. Nothing is
        # detected until the close tag completes.
        for char in open_tag + "content</tool_":
            detected = monitor.process_chunk(_make_sse_chunk(char))
            self.assertFalse(detected)
        self.assertEqual(
            monitor.accumulated_text, open_tag + "content</tool_"
        )

        # Chunk 4: the tail of the closing tag completes the envelope.
        detected = monitor.process_chunk(_make_sse_chunk('calls num_calls="1">'))
        self.assertTrue(detected)
        self.assertEqual(monitor.detected_tags, (open_tag, close_tag))

    def test_partial_tags_do_not_trigger_premature_detection(self):
        monitor = StreamMonitor()
        # Verify that a partial closing tag does not trigger detection
        detected = monitor.process_chunk(_make_sse_chunk("</tool_"))
        self.assertFalse(detected)
        self.assertIsNone(monitor.detected_tags)

        # Verify that completing the closing tag without an opening tag does not trigger detection
        detected = monitor.process_chunk(_make_sse_chunk('calls num_calls="1">'))
        self.assertFalse(detected)
        self.assertIsNone(monitor.detected_tags)

        # Verify detection occurs once the closing tag is seen with an opening tag
        open_tag = ToolCalls.render_open_tag(1)
        close_tag = ToolCalls.render_close_tag(1)

        monitor2 = StreamMonitor()
        detected = monitor2.process_chunk(_make_sse_chunk(open_tag))
        self.assertFalse(detected)
        detected = monitor2.process_chunk(_make_sse_chunk(close_tag))
        self.assertTrue(detected)


class TestRenderHelperInterop(unittest.TestCase):
    """The monitor must match tags built by the parser's render helpers.

    The other tests build their strings by hand, so none of them covers a regex
    that stops matching the real close tag — and a mismatch there silently
    disables envelope detection for every streamed reply.
    """

    def test_monitor_matches_helper_output_in_a_single_chunk(self):
        for count in (0, 1, 4):
            with self.subTest(count=count):
                monitor = StreamMonitor()
                open_tag = ToolCalls.render_open_tag(count)
                close_tag = ToolCalls.render_close_tag(count)

                detected = monitor.process_chunk(
                    _make_sse_chunk(f"prose{open_tag}body{close_tag}")
                )
                self.assertTrue(detected)
                self.assertEqual(monitor.detected_tags, (open_tag, close_tag))

    def test_monitor_matches_helper_output_split_across_chunks(self):
        count = 3
        open_tag = ToolCalls.render_open_tag(count)
        close_tag = ToolCalls.render_close_tag(count)
        monitor = StreamMonitor()

        # Split each tag at its midpoint so both halves arrive separately.
        halves = [
            open_tag[: len(open_tag) // 2],
            open_tag[len(open_tag) // 2 :],
            "body",
            close_tag[: len(close_tag) // 2],
            close_tag[len(close_tag) // 2 :],
        ]
        for half in halves[:-1]:
            detected = monitor.process_chunk(_make_sse_chunk(half))
            self.assertFalse(detected)
        self.assertIsNone(monitor.detected_tags)

        detected = monitor.process_chunk(_make_sse_chunk(halves[-1]))
        self.assertTrue(detected)
        self.assertEqual(monitor.detected_tags, (open_tag, close_tag))

    def test_close_pattern_source_matches_close_tags_and_captures_count(self):
        source = ToolCalls.close_pattern_source()
        compiled = re.compile(source)

        # The count slot must be the single capture group; the monitor reads group 1.
        match = compiled.match(ToolCalls.render_close_tag(7))
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "7")
        self.assertEqual(match.group(0), ToolCalls.render_close_tag(7))

        # An open tag must not satisfy the close pattern.
        self.assertIsNone(compiled.match(ToolCalls.render_open_tag(7)))


if __name__ == "__main__":
    unittest.main()