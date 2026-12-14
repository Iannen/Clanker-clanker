import json
import re

class StreamMonitor:
    def __init__(self):
        self.line_buffer = b""
        self.accumulated_text = ""
        self._checked_index = 0
        self._envelope_regex = re.compile(r'</tool_calls num_calls="(\d+)">')
        self.detected_tags = None

    def process_chunk(self, chunk: bytes) -> bool:
        self.line_buffer += chunk
        lines = self.line_buffer.split(b'\n')
        self.line_buffer = lines[-1]
        
        for line in lines[:-1]:
            if not line.startswith(b'data: '):
                continue
            
            payload = line[len(b'data: '):].decode('utf-8', errors='ignore')
            if payload.strip() == '[DONE]':
                continue
                
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                continue
                
            try:
                choices = data.get('choices', [])
                if not choices:
                    continue
                delta = choices[0].get('delta', {})
                content = delta.get('content')
                
                if isinstance(content, list):
                    text = "".join(
                        part.get('text', '') for part in content if isinstance(part, dict)
                    )
                    self.accumulated_text += text
                elif isinstance(content, str):
                    self.accumulated_text += content
            except Exception:
                continue
                
        if len(self.accumulated_text) == self._checked_index:
            return False
            
        search_start = max(0, self._checked_index - 32)
        match = self._envelope_regex.search(self.accumulated_text[search_start:])
        
        if match:
            count = match.group(1)
            open_tag = f'<tool_calls num_calls="{count}">'
            close_tag = match.group(0)
            
            if open_tag in self.accumulated_text:
                self.detected_tags = (open_tag, close_tag)
                return True
            else:
                self._checked_index = len(self.accumulated_text)
                return False
            
        self._checked_index = len(self.accumulated_text)
        return False