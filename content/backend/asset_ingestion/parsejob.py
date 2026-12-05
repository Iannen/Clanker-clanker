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
    _PREFIX = '<cf path="'
    _PATH_PATTERN = r'[^"]*'
    _SUFFIX = '">'

    path: str
    content: str

    @classmethod
    def open_tag(cls, path: str) -> str:
        return f"{cls._PREFIX}{path}{cls._SUFFIX}"

    @classmethod
    def close_tag(cls, path: str) -> str:
        # `path` is deliberately unused; the signature mirrors open_tag(path).
        return "</cf>"

    @classmethod
    def find_open(cls, text: str) -> re.Match[str] | None:
        pattern = (
            re.escape(cls._PREFIX)
            + f"({cls._PATH_PATTERN})"
            + re.escape(cls._SUFFIX)
        )
        return re.compile(pattern).search(text)

    @classmethod
    def find_close(cls, text: str) -> re.Match[str] | None:
        return re.compile(re.escape(cls.close_tag(""))).search(text)


@dataclass
class ToolCallBlock:
    children: list[Prose | CreateFile]

    @classmethod
    def open_tag(cls) -> str:
        return "<tcb>"

    @classmethod
    def close_tag(cls) -> str:
        return "</tcb>"

    @classmethod
    def find_open(cls, text: str) -> re.Match[str] | None:
        return re.compile(re.escape(cls.open_tag())).search(text)

    @classmethod
    def find_close(cls, text: str) -> re.Match[str] | None:
        return re.compile(re.escape(cls.close_tag())).search(text)


def _split_close(
    text: str, match: re.Match[str] | None
) -> tuple[str, str | None]:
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
                opener = ToolCallBlock.find_open(cursor)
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
                body, resume = _split_close(
                    cursor, ToolCallBlock.find_close(cursor)
                )
                cf_open = CreateFile.find_open(cursor)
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
                children[-1].content += ToolCallBlock.open_tag()
                state = _STATE_PARSEJOB
                continue

            content, resume = _split_close(
                cursor, CreateFile.find_close(cursor)
            )
            if resume is None:
                unterminated.append(open_offset)
                children[-1].content += ToolCallBlock.open_tag()
                state = _STATE_PARSEJOB
                continue

            nested.append(CreateFile(path, content))
            nested.append(Prose())
            consumed += len(cursor) - len(resume)
            cursor = resume
            state = _STATE_TCB

        return cls(children=children, unterminated=unterminated)