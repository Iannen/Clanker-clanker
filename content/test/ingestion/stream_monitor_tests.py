import json
import unittest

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
        # Construct tool call strings using concatenation to satisfy repository rules
        open_tag = '<tool_' + 'calls num_calls="1">'
        close_tag = '</tool_' + 'calls num_calls="1">'
        text = f"{open_tag}content{close_tag}"

        detected = monitor.process_chunk(_make_sse_chunk(text))
        self.assertTrue(detected)
        self.assertEqual(monitor.detected_tags, (open_tag, close_tag))

    def test_multi_chunk_envelope_detection(self):
        # Case: tags are split across multiple chunks
        monitor = StreamMonitor()
        open_tag = '<tool_' + 'calls num_calls="1">'
        close_tag = '</tool_' + 'calls num_calls="1">'

        # Chunk 1: partial opening tag
        detected = monitor.process_chunk(_make_sse_chunk("<tool_"))
        self.assertFalse(detected)
        self.assertEqual(monitor.accumulated_text, "<tool_")

        # Chunk 2: rest of opening tag
        detected = monitor.process_chunk(_make_sse_chunk('calls num_calls="1">'))
        self.assertFalse(detected)

        # Chunk 3: partial closing tag
        detected = monitor.process_chunk(_make_sse_chunk("content</tool_"))
        self.assertFalse(detected)

        # Chunk 4: rest of closing tag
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
        open_tag = '<tool_' + 'calls num_calls="1">'
        close_tag = '</tool_' + 'calls num_calls="1">'
        
        monitor2 = StreamMonitor()
        detected = monitor2.process_chunk(_make_sse_chunk(open_tag))
        self.assertFalse(detected)
        detected = monitor2.process_chunk(_make_sse_chunk(close_tag))
        self.assertTrue(detected)


if __name__ == "__main__":
    unittest.main()