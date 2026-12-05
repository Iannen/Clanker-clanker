import re
from dataclasses import dataclass, field

from backend.core import entities as e


@dataclass
class IngestionParseResult:
    creates: list[tuple[str, str]]
    updates: list[tuple[str, str]]
    deletes: list[str]
    errors: list[str]
    expanded: list[str] = field(default_factory=list)
    document_edits: list[tuple[str, str]] = field(default_factory=list)


# Known-verb tags. Any other <...> text is content, not an error.
_TAG_RE = re.compile(
    "(?P<show_open><show\\s+path=\"(?P<show_path>.+?)\"\\s*/>)"
    "|(?P<create_open><create\\s+path=\"(?P<create_path>.+?)\"\\s*>)"
    "|(?P<update_open><update\\s+path=\"(?P<update_path>.+?)\"\\s*>)"
    "|(?P<delete_open><delete\\s+path=\"(?P<delete_path>.+?)\"\\s*/>)"
    "|(?P<document_edit_open><document_edit\\s+name=\"(?P<document_edit_name>.+?)\"\\s*>)"
)

_KNOWN_VERB_RE = re.compile(r"<(create|update|delete|show|document_edit)")

_CLOSE_RE = re.compile(
    "^(?:"
    + "|".join(
        f"(?P<{v}_close>{re.escape(e.Delims.CLOSE_TMPL.format(verb=v))})"
        for v in ("create", "update", "document_edit")
    )
    + ")$"
)

_ENVELOPE_RE = re.compile(r"<tool_calls>(.*?)</tool_calls>", re.DOTALL)


class IngestionParser:
    """Structural scan parser.

    - Tags are matched anywhere in a line; prose around a tag on its line is dropped.
    - Known-verb tag-like text that fails to parse -> error, never silently skipped.
    - Close tags terminate the block only when they are the entire stripped line;
      content containing the close tag is rejected by structure (unclosed error).
    - Pass 2: leading/trailing blank lines are stripped from captured content.
    - Fence handling:
        * first line opens a fence (info string ignored, not preserved) and the last
          line is a bare fence -> both lines stripped; middle lines are content.
          Requires >= 2 fence lines; a single fence line is ambiguous -> error.
        * fenced block with zero content lines -> allowed (empty file).
        * unfenced block (neither edge fenced) -> content as-is; empty content allowed.
        * one-sided fence (opening only, or bare closing without opening) -> error.
        * closing fence must be bare; ```python as the last line is not a fence -> error.
        * fences inside content are preserved untouched at clean edges;
          one-sided nested-fence shapes error (documented, postponed).
    - Tags are only recognized inside <tool_calls>...</tool_calls> envelopes.
      Bare tags outside envelopes are ignored silently.
      Zero envelopes means no tool calls are recognized, silently.
      Malformed known-verb tags inside an envelope remain errors.
    - Contract unchanged: parse(raw_text) -> IngestionParseResult.
    """

    def parse(self, raw_text: str) -> IngestionParseResult:
        creates: list[tuple[str, str]] = []
        updates: list[tuple[str, str]] = []
        deletes: list[str] = []
        expanded: list[str] = []
        document_edits: list[tuple[str, str]] = []
        errors: list[str] = []

        for envelope in _ENVELOPE_RE.findall(raw_text):
            self._scan(envelope, creates, updates, deletes, expanded, document_edits, errors)

        return IngestionParseResult(
            creates=creates,
            updates=updates,
            deletes=deletes,
            errors=errors,
            expanded=expanded,
            document_edits=document_edits,
        )

    def _scan(self, raw_text, creates, updates, deletes, expanded, document_edits, errors):
        lines = raw_text.splitlines()

        i = 0
        n = len(lines)

        while i < n:
            line = lines[i]

            m = _TAG_RE.search(line)
            if m is not None:
                if m.group("show_open") is not None:
                    expanded.append(m.group("show_path").strip())
                    i += 1
                    continue
                if m.group("delete_open") is not None:
                    deletes.append(m.group("delete_path").strip())
                    i += 1
                    continue

                if m.group("create_open") is not None:
                    action = "create"
                    path = m.group("create_path").strip()
                    close_group = "create_close"
                elif m.group("update_open") is not None:
                    action = "update"
                    path = m.group("update_path").strip()
                    close_group = "update_close"
                else:
                    action = "document_edit"
                    path = m.group("document_edit_name").strip()
                    close_group = "document_edit_close"

                j = i + 1
                content_lines: list[str] = []
                found = False
                while j < n:
                    cm = _CLOSE_RE.match(lines[j].strip())
                    if cm and cm.group(close_group) is not None:
                        found = True
                        break
                    content_lines.append(lines[j])
                    j += 1

                if not found:
                    errors.append(f"Unclosed bookend for {action} '{path}'")
                    i += 1
                    continue

                content, error = self._finalize_content(content_lines, action, path)
                if error is not None:
                    errors.append(error)
                else:
                    if action == "create":
                        creates.append((path, content))
                    elif action == "update":
                        updates.append((path, content))
                    else:
                        document_edits.append((path, content))
                i = j + 1
                continue

            known = _KNOWN_VERB_RE.search(line)
            if known is not None:
                errors.append(f"Malformed {known.group(1)} tag: '{line.strip()}'")
                i += 1
                continue

            i += 1

    @staticmethod
    def _finalize_content(content_lines, action, path):
        start = 0
        while start < len(content_lines) and content_lines[start].strip() == "":
            start += 1
        end = len(content_lines)
        while end > start and content_lines[end - 1].strip() == "":
            end -= 1
        lines = content_lines[start:end]

        if not lines:
            return "", None

        first = lines[0].strip()
        last = lines[-1].strip()
        first_fence = first.startswith("```")
        last_bare_fence = last == "```"

        if first_fence or last_bare_fence:
            if len(lines) < 2:
                return None, f"Malformed fence block for {action} '{path}': ambiguous single fence line"
            if first_fence and last_bare_fence:
                return "\n".join(lines[1:-1]), None
            return None, f"Malformed fence block for {action} '{path}': one-sided fence"

        return "\n".join(lines), None