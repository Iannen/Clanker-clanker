from importlib import import_module

from backend.stdlib import re
from backend.core import entities as e


class SectionGeometryError(Exception):
    """Raised by apply-side geometry resolution when a section cannot be located."""


class PromptContentShaper:

    _TEMPLATE_NAMES = ("ParseResult", "ToolCalls", "Create", "Update", "Delete", "Show", "DocEdit", "SectionEdit", "RunTests",
                       "GitStatus", "GitBranches", "GitDiff", "GitCanMerge", "GitCanRebase")

    def process(self, content: str, file: e.File | None) -> str:
        if file is not None and file.name and file.name.endswith(".output-template"):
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

    def section_offsets(self, content: str, spec: e.TruncationSpec) -> tuple[int, int]:
        """Half-open character offsets [start, end) of the region a spec selects.

        Apply-side only. Strict: a bound that is given but not found, and a spec
        that declares no bounds at all, are both errors rather than degradations
        to whole-document replacement. Boundary lines are excluded — markers are
        not part of the returned region.
        """
        if not (
            self._bound_present(spec.from_line)
            or self._bound_present(spec.up_to)
            or self._bound_present(spec.tail_lines)
        ):
            raise SectionGeometryError(
                f"truncation spec for section '{spec.section}' declares no bounds; region would be the whole document"
            )

        lines = content.splitlines()
        n = len(lines)

        if self._bound_present(spec.from_line):
            from_idx = self._find_match_idx(lines, spec.from_line)
            if from_idx is None:
                raise SectionGeometryError(
                    f"from_line not found for section '{spec.section}': {spec.from_line!r}"
                )
            start = from_idx + 1
        else:
            start = 0

        if self._bound_present(spec.up_to):
            up_idx = self._find_match_idx(lines[start:], spec.up_to)
            if up_idx is None:
                raise SectionGeometryError(
                    f"up_to not found for section '{spec.section}': {spec.up_to!r}"
                )
            end = start + up_idx
        else:
            end = n

        if self._bound_present(spec.tail_lines) and spec.tail_lines >= 0:
            available = end - start
            if available > spec.tail_lines:
                start = end - spec.tail_lines

        if start > end:
            raise SectionGeometryError(
                f"inverted region for section '{spec.section}': [{start}, {end})"
            )

        offsets = self._line_offsets(content)
        return self._offset_at(offsets, content, start), self._offset_at(offsets, content, end)

    @staticmethod
    def _bound_present(value) -> bool:
        """Mirror split()'s notion of a bound: empty strings and negative tail_lines are absent."""
        if isinstance(value, str):
            return value != ""
        if value is None:
            return False
        if isinstance(value, int) and value < 0:
            return False
        return True

    @staticmethod
    def _line_offsets(content: str) -> list[int]:
        offsets: list[int] = []
        pos = 0
        for line in content.splitlines(keepends=True):
            offsets.append(pos)
            pos += len(line)
        return offsets

    @staticmethod
    def _offset_at(offsets: list[int], content: str, line_idx: int) -> int:
        if line_idx >= len(offsets):
            return len(content)
        return offsets[line_idx]

    def _evaluate_template(self, content: str) -> str:
        mod = import_module("backend.asset_ingestion.assistant_message_parser")
        try:
            names = {name: getattr(mod, name) for name in self._TEMPLATE_NAMES}
            return eval(content, names).reassemble_formatted()
        except Exception:
            return content

    def _find_match_idx(self, lines: list[str], pattern_str: str) -> int | None:
        try:
            pattern = re.compile(pattern_str)
        except re.error:
            return None

        for idx, line in enumerate(lines):
            if pattern.search(line):
                return idx
        return None