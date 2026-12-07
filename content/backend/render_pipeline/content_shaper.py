from importlib import import_module

from backend.stdlib import re
from backend.core import entities as e


class PromptContentShaper:

    _TOKEN_RE = re.compile(r'§([a-z_]+),\s*([a-z_]+)(?:,\s*([^§]+?))?(?:,\s*([^§]+?))?§')

    _TEMPLATE_NAMES = ("ParseResult", "ToolCalls", "Create", "Update", "Delete", "Show", "DocumentEdit")

    def process(self, content: str, file: e.File | None) -> str:
        if file is not None and file.name and file.name.endswith(".output-template"):
            content = self._substitute_placeholders(content)
            content = self._evaluate_template(content)
        truncation_spec = file.truncation_spec if file is not None else None
        head, middle, tail = self.split(content, truncation_spec)
        return middle.rstrip("\n")

    def split(self, content: str, spec: e.TruncationSpec | None) -> tuple[str, str, str]:
        lines = content.splitlines()
        if spec is None:
            middle = "\n".join(lines) + "\n" if lines else ""
            return "", middle, ""

        from_idx = self._find_match_idx(lines, spec.from_line) if spec.from_line else None
        if from_idx is not None:
            head_lines = lines[:from_idx + 1]
            middle_lines = lines[from_idx + 1:]
        else:
            head_lines = []
            middle_lines = lines

        up_idx = self._find_match_idx(middle_lines, spec.up_to) if spec.up_to else None
        if up_idx is not None:
            tail_lines_list = middle_lines[up_idx:]
            middle_lines = middle_lines[:up_idx]
        else:
            tail_lines_list = []

        middle_prefix = ""
        if spec.tail_lines is not None and spec.tail_lines >= 0 and len(middle_lines) > spec.tail_lines:
            discarded = middle_lines[:len(middle_lines) - spec.tail_lines]
            middle_lines = middle_lines[-spec.tail_lines:] if spec.tail_lines > 0 else []
            head_lines = head_lines + discarded
            middle_prefix = "**truncated**\n"

        head = "\n".join(head_lines) + "\n" if head_lines else ""
        if middle_lines:
            middle = middle_prefix + "\n".join(middle_lines) + "\n"
        elif middle_prefix:
            middle = middle_prefix
        else:
            middle = ""
        tail = "\n".join(tail_lines_list) + "\n" if tail_lines_list else ""
        return head, middle, tail

    def _evaluate_template(self, content: str) -> str:
        mod = import_module("backend.asset_ingestion.assistant_message_parser")
        try:
            names = {name: getattr(mod, name) for name in self._TEMPLATE_NAMES}
            return eval(content, names).reassemble_formatted()
        except Exception:
            return content

    def _substitute_placeholders(self, content: str) -> str:
        def _repl(m: re.Match) -> str:
            verb = m.group(1)
            op = m.group(2)
            arg1 = m.group(3).strip() if m.group(3) else None
            arg2 = m.group(4).strip() if m.group(4) else None

            if verb == "tool_calls":
                if op == "open":
                    return e.Delims.TOOL_CALLS_OPEN[1]
                if op == "close":
                    return e.Delims.TOOL_CALLS_CLOSE[1]
                return m.group(0)

            if op == "open":
                if arg1 is None:
                    return m.group(0)
                return e.Delims.OPEN_TMPL.format(verb=verb, path=arg1)
            elif op == "close":
                return e.Delims.CLOSE_TMPL.format(verb=verb)
            elif op == "selfclose":
                if arg1 is None:
                    return m.group(0)
                return e.Delims.SELF_CLOSE_TMPL.format(verb=verb, path=arg1)
            elif op == "open_name":
                if arg1 is None:
                    return m.group(0)
                return e.Delims.OPEN_NAME_TMPL.format(verb=verb, name=arg1)
            return m.group(0)

        return self._TOKEN_RE.sub(_repl, content)

    def _find_match_idx(self, lines: list[str], pattern_str: str) -> int | None:
        try:
            pattern = re.compile(pattern_str)
        except re.error:
            return None

        for idx, line in enumerate(lines):
            if pattern.search(line):
                return idx
        return None