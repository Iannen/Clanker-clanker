"""Standalone envelope scanner. Parallel to IngestionParser, wired into nothing."""

from __future__ import annotations

from dataclasses import dataclass

@dataclass(frozen=True)
class ToolCallBlock:
    OPEN = "<tcb>"
    CLOSE = "</tcb>"
    prose: str
    content: str

OPEN = ToolCallBlock.OPEN
CLOSE = ToolCallBlock.CLOSE

def attempt(text: str, prose: str) -> tuple[ToolCallBlock | None, str]:
    closer = text.find(CLOSE)
    if closer == -1:
        return None, text
    return ToolCallBlock(prose=prose, content=text[:closer]), text[closer + len(CLOSE):]


@dataclass(frozen=True)
class ParseJob:
    toolcalls: list[ToolCallBlock]
    prose: str
    unterminated: list[int]

    @property
    def has_errors(self) -> bool:
        return bool(self.unterminated)

    @classmethod
    def parse(cls, text: str) -> ParseJob:
        toolcalls: list[ToolCallBlock] = []
        unterminated: list[int] = []
        bank = ""
        consumed = 0
        cursor = text

        while True:
            opener = cursor.find(OPEN)
            if opener == -1:
                bank += cursor
                break

            # the opener is sliced off before the attempt, so the cursor
            # advances even when the envelope never terminates
            remainder = cursor[opener + len(OPEN):]
            bank += cursor[:opener]
            block, resume = attempt(remainder, bank)

            if block is None:
                bank += OPEN
                unterminated.append(consumed + opener)
                consumed += opener + len(OPEN)
                cursor = remainder
                continue

            toolcalls.append(block)
            bank = ""
            consumed += len(cursor) - len(resume)
            cursor = resume

        return cls(toolcalls=toolcalls, prose=bank, unterminated=unterminated)