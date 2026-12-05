"""Envelope scanner. Parallel to IngestionParser, and wired into nothing.

The detached status is verified, not assumed:
- asset_ingestion/__init__.py's star-import list does not include parsejob
- ingestion_service imports IngestionParser from .ingestion_parser, which is
  the module actually wired in
- controller.py, service_workers.py and map_extractor2.py never reference
  parsejob
- the only external consumer of the token constants is parsejob_tests.py,
  which reaches through the class attributes

Segments nest exactly one level: a ParseJob holds Prose segments and well-formed
tcb blocks, and each block holds Prose segments and CreateFile segments.
children is the sole access path; there are no derived accessors, because the
old result.prose meant trailing prose only, so a "join all Prose children"
helper would silently mean something other than its name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_STATE_PARSEJOB = "parsejob"
_STATE_TCB = "tcb"
_STATE_CF = "cf"


@dataclass
class Prose:
    """A run of text. Mutable: the parser appends to the segment it opened."""

    content: str = ""


@dataclass(frozen=True)
class CreateFile:
    """A <cf> envelope. Holds no prose, since prose preceding a cf attaches to
    its enclosing tcb."""

    # variable opener, so the pattern is the constant: strict anchor, no spaces
    # around '=', value grammar [^"]*. Quotes are excluded as a delimiter
    # definition, not validated here; the parser extracts and the caller
    # validates, including rejecting an empty path if that is invalid for them
    OPEN_RE = re.compile(r'<cf path="([^"]*)">')
    CLOSE = "</cf>"
    CLOSE_RE = re.compile(re.escape(CLOSE))

    path: str
    content: str


@dataclass(frozen=True)
class ToolCallBlock:
    OPEN = "<tcb>"
    CLOSE = "</tcb>"
    # derived from the literals above, so the token text has a single source
    OPEN_RE = re.compile(re.escape(OPEN))
    CLOSE_RE = re.compile(re.escape(CLOSE))

    children: list[Prose | CreateFile]


def _split_close(text: str, close: re.Pattern[str]) -> tuple[str, str | None]:
    """Split text at the first `close`, returning (before, after).

    `after` is None when the close token never occurs, which is the only failure
    the scanner can hit: an envelope whose close never arrives. Both the tcb and
    the cf states use this; the tcb state reads len(before) as the offset of its
    close token, so it can compare that against a cf opener.
    """
    match = close.search(text)
    if match is None:
        return text, None
    return text[:match.start()], text[match.end():]


@dataclass(frozen=True)
class ParseJob:
    children: list[Prose | ToolCallBlock]
    unterminated: list[int]

    @property
    def has_errors(self) -> bool:
        return bool(self.unterminated)

    @classmethod
    def parse(cls, text: str) -> ParseJob:
        # a Prose at document start, so children strictly alternates
        # Prose / block / Prose and a walk needs no nil checks
        children: list[Prose | ToolCallBlock] = [Prose()]
        unterminated: list[int] = []
        consumed = 0
        cursor = text
        state = _STATE_PARSEJOB
        path = ""
        open_offset = 0
        # the block being filled and the segments inside it. The block joins
        # children only once its close has been seen, so a rejected envelope
        # takes its children with it
        block = ToolCallBlock(children=[])
        nested: list[Prose | CreateFile] = []

        # consumed is always the absolute offset at which cursor starts. Every
        # branch that moves the cursor advances it by exactly the span it
        # consumes, and neither rejection branch moves the cursor at all, which
        # is what makes a single global counter safe across the three states
        while True:
            if state == _STATE_PARSEJOB:
                opener = ToolCallBlock.OPEN_RE.search(cursor)
                if opener is None:
                    children[-1].content += cursor
                    break

                children[-1].content += cursor[:opener.start()]
                open_offset = consumed + opener.start()
                consumed += opener.end()
                cursor = cursor[opener.end():]
                nested = [Prose()]
                block = ToolCallBlock(children=nested)
                state = _STATE_TCB
                continue

            if state == _STATE_TCB:
                body, resume = _split_close(cursor, ToolCallBlock.CLOSE_RE)
                cf_open = CreateFile.OPEN_RE.search(cursor)
                # only the tokens this state expects: a second tcb opener and a
                # malformed cf opener are both ordinary prose
                descends = (
                    cf_open is not None
                    and (resume is None or cf_open.start() < len(body))
                )

                if descends:
                    nested[-1].content += cursor[:cf_open.start()]
                    path = cf_open.group(1)
                    consumed += cf_open.end()
                    cursor = cursor[cf_open.end():]
                    state = _STATE_CF
                    continue

                if resume is not None:
                    nested[-1].content += body
                    consumed += len(cursor) - len(resume)
                    cursor = resume
                    children.append(block)
                    children.append(Prose())
                    state = _STATE_PARSEJOB
                    continue

                # no tcb close remains: the envelope never terminates, the block
                # dies with its children, and the opener's literal text
                # continues the enclosing prose segment
                unterminated.append(open_offset)
                children[-1].content += ToolCallBlock.OPEN
                state = _STATE_PARSEJOB
                continue

            # _STATE_CF: only a cf close is expected here
            content, resume = _split_close(cursor, CreateFile.CLOSE_RE)
            if resume is None:
                # an unterminated cf swallows the tcb close as content, so it
                # always implies an unterminated tcb. Only the tcb offset is
                # recorded; the caller reads forward from it to find out which
                # token failed
                unterminated.append(open_offset)
                children[-1].content += ToolCallBlock.OPEN
                state = _STATE_PARSEJOB
                continue

            nested.append(CreateFile(path, content))
            nested.append(Prose())
            consumed += len(cursor) - len(resume)
            cursor = resume
            state = _STATE_TCB

        return cls(children=children, unterminated=unterminated)