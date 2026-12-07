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

    def __str__(self):
        return f"Unclosed {self.open_tag} at position {self.pos}"

class Parser:
    transitions = ()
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

    @classmethod
    def _declared_slots(cls) -> dict[str, str]:
        """Map slot attribute names (e.g. 'path') to slot markers (e.g. '$path')."""
        return {
            name: val
            for name, val in cls.__dict__.items()
            if isinstance(val, str) and val.startswith("$")
        }

    def __init__(
        self,
        children=None,
        *,
        tag_attrs: tuple[str, ...] | None = None,
        errs: list | None = None,
        **slots: str,
    ):
        self.children = list(children) if children is not None else []
        self.errs = list(errs) if errs is not None else []

        if tag_attrs is not None and slots:
            raise ValueError(
                f"Cannot pass both tag_attrs and slot keyword arguments to {self.__class__.__name__}"
            )

        declared = self.__class__._declared_slots()
        unknown_keys = set(slots) - set(declared)
        if unknown_keys:
            unknown_str = ", ".join(sorted(unknown_keys))
            raise TypeError(f"Unknown slot argument(s) for {self.__class__.__name__}: {unknown_str}")

        if tag_attrs is not None:
            self.tag_attrs = tuple(tag_attrs)
        elif slots:
            source_attr = "SELF_CLOSING" if getattr(self.__class__, "SELF_CLOSING", None) else "OPEN"
            ordered_markers = self.__class__._slot_markers(source_attr)
            if not ordered_markers:
                ordered_markers = list(declared.values())
            marker_to_val = {declared[k]: v for k, v in slots.items()}
            self.tag_attrs = tuple(
                marker_to_val[m] for m in ordered_markers if m in marker_to_val
            )
        else:
            self.tag_attrs = ()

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

    @classmethod
    def _first_literal_prefix(cls, attr: str) -> str | None:
        parts = cls._literal_parts(attr)
        if not parts:
            return None
        prefix = parts if isinstance(parts, str) else parts[0]
        return prefix if prefix else None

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

    @staticmethod
    def _clean_for_persistence_text(text: str) -> str:
        """Trim outer blank lines and remove matching enveloping fences (with optional info string)."""
        lines = text.splitlines()

        def _strip_blank_lines(seq: list[str]) -> list[str]:
            start = 0
            end = len(seq)
            while start < end and seq[start].strip() == "":
                start += 1
            while end > start and seq[end - 1].strip() == "":
                end -= 1
            return seq[start:end]

        lines = _strip_blank_lines(lines)
        if len(lines) >= 2:
            open_match = re.match(r"^[ \t]*(`{3,}|'{3,})[^\n]*$", lines[0])
            close_line = lines[-1].strip()
            if open_match:
                fence_run = open_match.group(1)
                fence_char = fence_run[0]
                if close_line == fence_char * len(fence_run):
                    lines = lines[1:-1]

        return "\n".join(lines)

    def to_persist(self) -> str:
        """Return cleaned text/content for disk persistence without mutating children."""
        parts: list[str] = []
        for child in self.children:
            if isinstance(child, str):
                parts.append(self._clean_for_persistence_text(child))
            elif isinstance(child, Parser):
                parts.append(child.to_persist())
        return "\n".join(p for p in parts if p != "")

    @staticmethod
    def _normalize_presentation_text(text: str) -> str:
        """Normalize excessive blank lines for clean display/prompt presentation."""
        return re.sub(r"\n{3,}", "\n\n", text)

    def reassemble_formatted(self) -> str:
        """Walk the tree and format tags/content with newlines for display/prompt presentation."""
        if getattr(self.__class__, "SELF_CLOSING", None):
            return self.__class__.build_pattern("SELF_CLOSING", self.tag_attrs)

        rendered_children: list[str] = []
        for child in self.children:
            if isinstance(child, str):
                text = self._normalize_presentation_text(child)
                if text:
                    rendered_children.append(text)
            elif isinstance(child, Parser):
                rendered_children.append(child.reassemble_formatted())

        if self.root:
            return self._normalize_presentation_text("\n".join(rendered_children))

        open_tag = self.__class__.build_pattern("OPEN", self.tag_attrs)
        close_tag = self.__class__.build_pattern("CLOSE", self._slot_values_dict())
        if not rendered_children:
            return f"{open_tag}{close_tag}"

        body = self._normalize_presentation_text("\n".join(rendered_children))
        return f"{open_tag}\n{body}\n{close_tag}"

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

        prefixes: list[str] = []
        for t in cls.transitions:
            p = t._first_literal_prefix("SELF_CLOSING") or t._first_literal_prefix("OPEN")
            if p:
                prefixes.append(p)
        if not cls.root:
            close_p = cls._first_literal_prefix("CLOSE")
            if close_p:
                prefixes.append(close_p)
        first_chars = {p[0] for p in prefixes}

        n = len(text)
        while idx < n:
            if first_chars and text[idx] not in first_chars:
                idx += 1
                continue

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
    CLOSE = ('</{TAG} path="', '$path', '">')
    path = "$path"


class Update(Parser):
    TAG = "update"
    OPEN = ('<{TAG} path="', '$path', '">')
    CLOSE = ('</{TAG} path="', '$path', '">')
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
    CLOSE = ('</{TAG} name="', '$name', '">')
    name = "$name"


class ToolCalls(Parser):
    TAG = "tool_calls"
    OPEN = ("<{TAG}>",)
    CLOSE = ("</{TAG}>",)
    transitions = [Create, Update, Delete, Show, DocumentEdit]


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
        """prose<tool_calls>prose<create path="hello.py">print("hi")</create path="hello.py">prose</tool_calls>prose""",
        """start<tool_calls><update path="a.py">v2</update path="a.py"></tool_calls>mid<tool_calls><delete path="old.py"/></tool_calls>end""",
        """before<tool_calls></tool_calls>after""",
        """just plain prose with no tags""",
        """<tool_calls><show path="readme.md"/><document_edit name="spec">edit body</document_edit name="spec"></tool_calls>""",
        """<tool_calls><create path="empty.txt"></create path="empty.txt"></tool_calls>""",
    ]

    for case in cases_with_no_errs:
        parser = ParseResult.from_text(case)
        output = parser.reassemble()
        assert output == case, f"Mismatch:\n  IN : {case}\n  OUT: {output}"
        assert parser.errs == [], f"Unexpected errors for {case!r}: {parser.errs}"

    # Literal bare closer inside body does not prematurely close slot-aware Create
    bare_inside = '<tool_calls><create path="a.py">literal </create> text</create path="a.py"></tool_calls>'
    bare_tree = ParseResult.from_text(bare_inside)
    assert bare_tree.errs == []
    assert bare_tree.reassemble() == bare_inside
    creates = bare_tree.get(Create)
    assert len(creates) == 1
    assert creates[0].children == ["literal </create> text"]

    # Slot-aware closer mismatch on Create
    bad_create = '<tool_calls><create path="a.py">body</create path="b.py"></tool_calls>'
    bad_create_tree = ParseResult.from_text(bad_create)
    assert len(bad_create_tree.errs) == 1
    assert bad_create_tree.get(Create) == []
    assert isinstance(bad_create_tree.errs[0], UnclosedTagError)

    # Ergonomic instantiation with slot kwargs and default children/errs
    c = Create(["    def f():\n        return 1\n"], path="mod.py")
    assert c.path == "mod.py"
    assert c.errs == []
    assert c.reassemble() == '<create path="mod.py">    def f():\n        return 1\n</create path="mod.py">'

    # Conflicting tag_attrs and slot kwargs raises ValueError
    try:
        Create(tag_attrs=("a.py",), path="b.py")
        assert False, "Expected ValueError"
    except ValueError:
        pass

    # Persistence cleaning handles info strings, indentation, and blank lines without mutating reassemble()
    for raw, expected in [
        ("\n\n  '''infostring\n    def f():\n        return 1\n  '''\n\n", "    def f():\n        return 1"),
        ("\n'''\ndef g():\n    pass\n'''\n", "def g():\n    pass"),
        ("'''infostring\ncontent\n'''", "content"),
    ]:
        node = Create([raw], path="mod.py")
        assert node.to_persist() == expected
        assert node.reassemble() == f'<create path="mod.py">{raw}</create path="mod.py">'

    # Presentation formatting normalizes excess newlines across a parsed tree without mutating reassemble()
    noisy_parsed = ParseResult.from_text("hello\n\n\n\n<tool_calls></tool_calls>\n\n\nworld")
    assert noisy_parsed.reassemble_formatted() == "hello\n\n<tool_calls></tool_calls>\n\nworld"
    assert noisy_parsed.reassemble() == "hello\n\n\n\n<tool_calls></tool_calls>\n\n\nworld"

    print("ALL TESTS PASSED")


if __name__ == "__main__":
    test()