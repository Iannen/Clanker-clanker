#!/usr/bin/env -S python3 -B

import re


class EndToken:
    pass


class NoMatch:
    pass


class UnclosedTagError:
    def __init__(self, open_tag: str, pos: int):
        self.open_tag = open_tag
        self.pos = pos


class Parser:
    transitions = []
    root = False
    tag_attrs = ()
    TAG: str | None = None
    OPEN = None
    CLOSE = None
    SELF_CLOSING = None

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        tag = cls.__dict__.get("TAG")
        if tag is not None:
            for attr in ("OPEN", "CLOSE", "SELF_CLOSING"):
                val = cls.__dict__.get(attr)
                if isinstance(val, str):
                    setattr(cls, attr, val.replace("{TAG}", tag))
                elif isinstance(val, (tuple, list)):
                    setattr(
                        cls,
                        attr,
                        type(val)(
                            item.replace("{TAG}", tag) if isinstance(item, str) else item
                            for item in val
                        ),
                    )

    def __init__(self, children, tag_attrs=(), errs=None):
        self.children = children
        self.tag_attrs = tag_attrs
        self.errs = errs if errs is not None else []
        self._bind_slot_attrs()

    def _bind_slot_attrs(self):
        slots = {
            val: name
            for name, val in self.__class__.__dict__.items()
            if isinstance(val, str) and val.startswith("$")
        }
        source_attr = "SELF_CLOSING" if getattr(self.__class__, "SELF_CLOSING", None) else "OPEN"
        parts = getattr(self.__class__, source_attr, ())
        if isinstance(parts, (tuple, list)):
            ordered_markers = [p for p in parts if isinstance(p, str) and p.startswith("$")]
        else:
            ordered_markers = []
        if not ordered_markers:
            ordered_markers = list(slots.keys())
        for marker, value in zip(ordered_markers, self.tag_attrs):
            attr_name = slots.get(marker)
            if attr_name:
                setattr(self, attr_name, value)

    def get(self, cls: type["Parser"]) -> list["Parser"]:
        found: list["Parser"] = []
        for child in self.children:
            if isinstance(child, cls):
                found.append(child)
            if isinstance(child, Parser):
                found.extend(child.get(cls))
        return found

    @classmethod
    def _literal_parts(cls, attr: str):
        parts = getattr(cls, attr, None)
        if not parts:
            return None
        if isinstance(parts, str):
            return parts
        return tuple(p for p in parts if not (isinstance(p, str) and p.startswith("$")))

    def reassemble(self) -> str:
        if getattr(self.__class__, "SELF_CLOSING", None):
            return self.__class__.build_pattern("SELF_CLOSING", self.tag_attrs)
        open_tag = self.__class__.build_pattern("OPEN", self.tag_attrs)
        close_tag = self.__class__.build_pattern("CLOSE", ())
        parts = [open_tag]
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            elif isinstance(child, Parser):
                parts.append(child.reassemble())
        parts.append(close_tag)
        return "".join(parts)

    @classmethod
    def match_pattern(cls, attr: str, text: str):
        parts = cls._literal_parts(attr)
        if not parts:
            return None
        if isinstance(parts, str):
            return () if text.startswith(parts) else None

        pattern = "^" + "([^\"]*?)".join(re.escape(p) for p in parts)
        m = re.match(pattern, text)
        return m.groups() if m else None

    @classmethod
    def build_pattern(cls, attr: str, args: tuple[str, ...] = ()) -> str:
        parts = cls._literal_parts(attr)
        if not parts:
            return ""
        if isinstance(parts, str):
            return parts

        out = [parts[0]]
        for arg, sep in zip(args, parts[1:]):
            out.append(arg)
            out.append(sep)
        return "".join(out)

    @classmethod
    def open_tag(cls, text: str, idx: int):
        if cls.root:
            return (), idx
        args = cls.match_pattern("OPEN", text[idx:])
        if args is None:
            return None, idx
        matched_len = len(cls.build_pattern("OPEN", args))
        return args, idx + matched_len

    @classmethod
    def end_tag(cls, text: str, idx: int):
        args = cls.match_pattern("CLOSE", text[idx:])
        if args is None:
            return NoMatch(), idx
        matched_len = len(cls.build_pattern("CLOSE", args))
        return EndToken(), idx + matched_len

    @classmethod
    def parse(cls, text: str, idx: int = 0, errs: list | None = None):
        if errs is None:
            errs = []

        if not cls.root and getattr(cls, "SELF_CLOSING", None):
            args = cls.match_pattern("SELF_CLOSING", text[idx:])
            if args is None:
                return NoMatch(), idx
            matched_len = len(cls.build_pattern("SELF_CLOSING", args))
            return cls([], tag_attrs=args, errs=errs), idx + matched_len

        open_start = idx
        open_args = ()
        if not cls.root:
            open_args, next_idx = cls.open_tag(text, idx)
            if open_args is None:
                return NoMatch(), idx
            idx = next_idx

        children = []
        acc_start = idx
        funcs = [t.parse for t in cls.transitions]
        end_tag = getattr(cls, "end_tag", None)
        has_end_tag = callable(end_tag)

        n = len(text)
        while idx < n:
            result = NoMatch()
            next_idx = idx
            for func in funcs:
                result, next_idx = func(text, idx, errs)
                if isinstance(result, (Parser, EndToken, UnclosedTagError)):
                    break
            if not isinstance(result, (Parser, EndToken, UnclosedTagError)) and has_end_tag:
                result, next_idx = end_tag(text, idx)

            match result:
                case Parser():
                    if acc_start < idx:
                        children.append(text[acc_start:idx])
                    children.append(result)
                    idx = next_idx
                    acc_start = idx
                case UnclosedTagError():
                    errs.append(result)
                    idx += 1
                case EndToken():
                    if acc_start < idx:
                        children.append(text[acc_start:idx])
                    return cls(children, tag_attrs=open_args, errs=errs), next_idx
                case NoMatch():
                    idx += 1

        if cls.root:
            if acc_start < idx:
                children.append(text[acc_start:idx])
            return cls(children, errs=errs), idx
        else:
            open_str = cls.build_pattern("OPEN", open_args)
            return UnclosedTagError(open_str, open_start), open_start


class Create(Parser):
    TAG = "create"
    OPEN = ('<{TAG} path="', '$path', '">')
    CLOSE = ("</{TAG}>",)
    path = "$path"


class Update(Parser):
    TAG = "update"
    OPEN = ('<{TAG} path="', '$path', '">')
    CLOSE = ("</{TAG}>",)
    path = "$path"


class Delete(Parser):
    TAG = "delete"
    SELF_CLOSING = ('<{TAG} path="', '$path', '"/>')
    path = "$path"


class Show(Parser):
    TAG = "show"
    SELF_CLOSING = ('<{TAG} path="', '$path', '"/>')
    path = "$path"


class DocumentEdit(Parser):
    TAG = "document_edit"
    OPEN = ('<{TAG} name="', '$name', '">')
    CLOSE = ("</{TAG}>",)
    name = "$name"


class ToolCalls(Parser):
    TAG = "tool_calls"
    OPEN = ("<{TAG}>",)
    CLOSE = ("</{TAG}>",)
    transitions = [Create, Update, Delete, Show, DocumentEdit]


class ParseResult(Parser):
    root = True
    transitions = [ToolCalls]


def test():
    cases_with_no_errs = [
        """prose<tool_calls>prose</tool_calls>prose""",
        """prose<tool_calls>prose<create path="hello.py">print("hi")</create>prose</tool_calls>prose""",
        """start<tool_calls><update path="a.py">v2</update></tool_calls>mid<tool_calls><delete path="old.py"/></tool_calls>end""",
        """before<tool_calls></tool_calls>after""",
        """just plain prose with no tags""",
        """<tool_calls><show path="readme.md"/><document_edit name="spec">edit body</document_edit></tool_calls>""",
        """<tool_calls><create path="empty.txt"></create></tool_calls>""",
    ]

    for case in cases_with_no_errs:
        parser, _ = ParseResult.parse(case)
        output = parser.reassemble()
        assert output == case, f"Mismatch:\n  IN : {case}\n  OUT: {output}"
        assert parser.errs == [], f"Unexpected errors for {case!r}: {parser.errs}"

    # Outside whitespace and newlines remain prose / content in the tree
    spaced_input = "  \n<tool_calls>\n  <create path=\"a.py\">body</create>\n</tool_calls>\n  "
    spaced_tree, _ = ParseResult.parse(spaced_input)
    assert spaced_tree.reassemble() == spaced_input
    assert spaced_tree.errs == []
    assert spaced_tree.children[0] == "  \n"
    assert spaced_tree.children[-1] == "\n  "

    # Querying nodes via result.get(cls)
    mixed_input = (
        "<tool_calls>"
        '<create path="one.py">1</create>'
        '<update path="two.py">2</update>'
        '<delete path="gone.py"/>'
        '<show path="note.md"/>'
        '<document_edit name="plan">steps</document_edit>'
        '<create path="three.py">3</create>'
        "</tool_calls>"
    )
    mixed_tree, _ = ParseResult.parse(mixed_input)
    assert mixed_tree.reassemble() == mixed_input
    assert [n.path for n in mixed_tree.get(Create)] == ["one.py", "three.py"]
    assert [n.path for n in mixed_tree.get(Update)] == ["two.py"]
    assert [n.path for n in mixed_tree.get(Delete)] == ["gone.py"]
    assert [n.path for n in mixed_tree.get(Show)] == ["note.md"]
    assert [n.name for n in mixed_tree.get(DocumentEdit)] == ["plan"]
    print("GET OK:", [n.path for n in mixed_tree.get(Create)])

    # Unclosed container and unclosed inner tag
    unclosed_tc_case = """before<tool_calls>unclosed content"""
    unclosed_tc_tree, _ = ParseResult.parse(unclosed_tc_case)
    assert unclosed_tc_tree.reassemble() == unclosed_tc_case
    assert unclosed_tc_tree.get(ToolCalls) == []
    assert len(unclosed_tc_tree.errs) == 1
    assert isinstance(unclosed_tc_tree.errs[0], UnclosedTagError)
    assert unclosed_tc_tree.errs[0].open_tag == "<tool_calls>"
    assert unclosed_tc_tree.errs[0].pos == len("before")

    unclosed_create_case = """<tool_calls><create path="unclosed.py">no close</tool_calls>"""
    unclosed_create_tree, _ = ParseResult.parse(unclosed_create_case)
    assert unclosed_create_tree.reassemble() == unclosed_create_case
    assert unclosed_create_tree.get(Create) == []
    assert len(unclosed_create_tree.errs) == 1
    assert isinstance(unclosed_create_tree.errs[0], UnclosedTagError)
    assert unclosed_create_tree.errs[0].open_tag == '<create path="unclosed.py">'
    assert unclosed_create_tree.errs[0].pos == len("<tool_calls>")

    # Strict spacing inside tags: extra space before /> is not matched as Show
    loose_close_input = """<tool_calls><show path="loose.md" /></tool_calls>"""
    loose_tree, _ = ParseResult.parse(loose_close_input)
    assert loose_tree.reassemble() == loose_close_input
    assert loose_tree.get(Show) == []

    # Tags outside <tool_calls> are not parsed as tool call nodes
    outside_input = """<create path="outside.py">nope</create>"""
    outside_tree, _ = ParseResult.parse(outside_input)
    assert outside_tree.reassemble() == outside_input
    assert outside_tree.get(Create) == []


if __name__ == "__main__":
    test()