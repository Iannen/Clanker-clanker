from __future__ import annotations

import re
from dataclasses import dataclass

_STATE_PARSEJOB = "parsejob"
_STATE_TCB = "tcb"
_STATE_CF = "cf"


@dataclass
class Prose:
    content: str = ""


@dataclass
class CreateFile:
    OPEN_RE = re.compile(r'<cf path="([^"]*)">')
    CLOSE = "</cf>"
    CLOSE_RE = re.compile(re.escape(CLOSE))

    path: str
    content: str


@dataclass
class ToolCallBlock:
    OPEN = "<tcb>"
    CLOSE = "</tcb>"
    OPEN_RE = re.compile(re.escape(OPEN))
    CLOSE_RE = re.compile(re.escape(CLOSE))

    children: list[Prose | CreateFile]


def _split_close(text: str, close: re.Pattern[str]) -> tuple[str, str | None]:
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
        children: list[Prose | ToolCallBlock] = [Prose()]
        unterminated: list[int] = []
        consumed = 0
        cursor = text
        state = _STATE_PARSEJOB
        path = ""
        open_offset = 0
        block = ToolCallBlock(children=[])
        nested: list[Prose | CreateFile] = []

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

                unterminated.append(open_offset)
                children[-1].content += ToolCallBlock.OPEN
                state = _STATE_PARSEJOB
                continue

            content, resume = _split_close(cursor, CreateFile.CLOSE_RE)
            if resume is None:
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