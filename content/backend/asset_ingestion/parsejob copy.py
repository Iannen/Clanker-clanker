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
        ordered_markers = self.__class__._slot_markers(source_attr)
        if not ordered_markers:
            ordered_markers = list(slots.keys())
        for marker, value in zip(ordered_markers, self.tag_attrs):
            attr_name = slots.get(marker)
            if attr_name:
                setattr(self, attr_name, value)

    def _slot_values_dict(self) -> dict[str, str]:
        values: dict[str, str] = {}
        for attr_name, val in self.__class__.__dict__.items():
            if isinstance(val, str) and val.startswith("$") and hasattr(self, attr_name):
                values[val] = getattr(self, attr_name)
        return values

    def get(self, cls: type["Parser"]) -> list["Parser"]:
        found: list["Parser"] = []
        for child in self.children:
            if isinstance(child, cls):
                found.append(child)
            if isinstance(child, Parser):
                found.extend(child.get(cls))
        return found

    @classmethod
    def _slot_markers(cls, attr: str) -> list[str]:
        parts = getattr(cls, attr, None)
        if not isinstance(parts, (tuple, list)):
            return []
        return [p for p in parts if isinstance(p, str) and p.startswith("$")]

    @classmethod
    def _slot_value_map(cls, attr: str, values: tuple[str, ...]) -> dict[str, str]:
        markers = cls._slot_markers(attr)
        return dict(zip(markers, values))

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
        close_tag = self.__class__.build_pattern("CLOSE", self._slot_values_dict())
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
    def build_pattern(cls, attr: str, args: tuple[str, ...] | dict[str, str] = ()) -> str:
        raw = getattr(cls, attr, None)
        if not raw:
            return ""
        if isinstance(raw, str):
            return raw

        if isinstance(args, dict):
            out: list[str] = []
            for item in raw:
                if isinstance(item, str) and item.startswith("$"):
                    out.append(args.get(item, ""))
                elif isinstance(item, str):
                    out.append(item)
            return "".join(out)

        parts = cls._literal_parts(attr)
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
    def end_tag(cls, text: str, idx: int, open_slots: dict[str, str] | None = None):
        args = cls.match_pattern("CLOSE", text[idx:])
        if args is None:
            return NoMatch(), idx

        if open_slots:
            close_slots = cls._slot_value_map("CLOSE", args)
            for marker, close_val in close_slots.items():
                if marker in open_slots and open_slots[marker] != close_val:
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
        open_slots: dict[str, str] = {}
        if not cls.root:
            open_args, next_idx = cls.open_tag(text, idx)
            if open_args is None:
                return NoMatch(), idx
            open_slots = cls._slot_value_map("OPEN", open_args)
            idx = next_idx

        children = []
        acc_start = idx
        funcs = [t.parse for t in cls.transitions]
        match_end = (lambda t, i: cls.end_tag(t, i, open_slots)) if not cls.root else None

        n = len(text)
        while idx < n:
            result = NoMatch()
            next_idx = idx
            for func in funcs:
                result, next_idx = func(text, idx, errs)
                if isinstance(result, (Parser, EndToken, UnclosedTagError)):
                    break
            if not isinstance(result, (Parser, EndToken, UnclosedTagError)) and match_end is not None:
                result, next_idx = match_end(text, idx)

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


class ExampleToolCall(Parser):
    TAG = "example"
    OPEN = ('<{TAG} path="', '$path', '" var="', '$var', '">')
    CLOSE = ('</{TAG} path="', '$path', '">')
    path = "$path"
    var = "$var"


class ToolCalls(Parser):
    TAG = "tool_calls"
    OPEN = ("<{TAG}>",)
    CLOSE = ("</{TAG}>",)
    transitions = [Create, Update, Delete, Show, DocumentEdit, ExampleToolCall]


class ParseResult(Parser):
    root = True
    transitions = [ToolCalls]

    @classmethod
    def from_text(cls, text: str) -> "ParseResult":
        tree, _ = super().parse(text)
        return tree


def test():
    cases_with_no_errs = [
        """prose<tool_calls>prose</tool_calls>prose""",
        """prose<tool_calls>prose<create path="hello.py">print("hi")</create>prose</tool_calls>prose""",
        """start<tool_calls><update path="a.py">v2</update></tool_calls>mid<tool_calls><delete path="old.py"/></tool_calls>end""",
        """before<tool_calls></tool_calls>after""",
        """just plain prose with no tags""",
        """<tool_calls><show path="readme.md"/><document_edit name="spec">edit body</document_edit></tool_calls>""",
        """<tool_calls><create path="empty.txt"></create></tool_calls>""",
        """<tool_calls><example path="foo.py" var="alpha">body</example path="foo.py"></tool_calls>""",
    ]

    for case in cases_with_no_errs:
        parser = ParseResult.from_text(case)
        output = parser.reassemble()
        assert output == case, f"Mismatch:\n  IN : {case}\n  OUT: {output}"
        assert parser.errs == [], f"Unexpected errors for {case!r}: {parser.errs}"

    # ExampleToolCall binds both path and var, and closes on matching path
    ex_input = '<tool_calls><example path="src/app.py" var="mode1">payload</example path="src/app.py"></tool_calls>'
    ex_tree = ParseResult.from_text(ex_input)
    assert ex_tree.reassemble() == ex_input
    examples = ex_tree.get(ExampleToolCall)
    assert len(examples) == 1
    assert examples[0].path == "src/app.py"
    assert examples[0].var == "mode1"
    assert examples[0].children == ["payload"]
    print("EXAMPLE OK:", examples[0].path, examples[0].var)

    # Mismatched path in close tag does not close ExampleToolCall
    mismatch_input = '<tool_calls><example path="a.py" var="v1">body</example path="b.py"></tool_calls>'
    mismatch_tree = ParseResult.from_text(mismatch_input)
    assert mismatch_tree.reassemble() == mismatch_input
    assert mismatch_tree.get(ExampleToolCall) == []
    assert len(mismatch_tree.errs) == 1
    assert mismatch_tree.errs[0].open_tag == '<example path="a.py" var="v1">'

    # Reversed slot order in CLOSE (using dict build_pattern)
    class ReversedClose(Parser):
        TAG = "rev"
        OPEN = ('<{TAG} a="', '$a', '" b="', '$b', '">')
        CLOSE = ('</{TAG} b="', '$b', '" a="', '$a', '">')
        a = "$a"
        b = "$b"

    assert ReversedClose.build_pattern("CLOSE", {"$a": "1", "$b": "2"}) == '</rev b="2" a="1">'


if __name__ == "__main__":
    test()