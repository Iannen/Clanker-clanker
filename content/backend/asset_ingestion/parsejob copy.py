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


class CF(Parser):
    TAG = "cf"
    OPEN = ('<{TAG} path="', '$path', '">')
    CLOSE = ("</{TAG}>",)
    path = "$path"


class DF(Parser):
    TAG = "df"
    SELF_CLOSING = ('<{TAG} path="', '$path', '" />')
    path = "$path"


class TCB(Parser):
    TAG = "tcb"
    OPEN = ("<{TAG}>",)
    CLOSE = ("</{TAG}>",)
    transitions = [CF, DF]


class ParseResult(Parser):
    root = True
    transitions = [TCB]


def test():
    cases_with_no_errs = [
        """prose<tcb>prose</tcb>prose""",
        """prose<tcb>prose<cf path="hello">fcontent</cf>prose</tcb>prose""",
        """start<tcb>one</tcb>mid<tcb>two</tcb>end""",
        """before<tcb></tcb>after""",
        """just plain prose with no tags""",
        """<tcb><cf path="a">one</cf><cf path="b">two</cf></tcb>""",
        """<tcb><cf path="empty"></cf></tcb>""",
        """<tcb><df path="drop.md" /></tcb>""",
    ]

    for case in cases_with_no_errs:
        parser, _ = ParseResult.parse(case)
        output = parser.reassemble()
        assert output == case, f"Mismatch:\n  IN : {case}\n  OUT: {output}"
        assert parser.errs == [], f"Unexpected errors for {case!r}: {parser.errs}"

    unclosed_tcb_case = """before<tcb>unclosed content without closing tag"""
    unclosed_tcb_tree, _ = ParseResult.parse(unclosed_tcb_case)
    assert unclosed_tcb_tree.reassemble() == unclosed_tcb_case
    assert not any(isinstance(c, TCB) for c in unclosed_tcb_tree.children)
    assert len(unclosed_tcb_tree.errs) == 1
    assert isinstance(unclosed_tcb_tree.errs[0], UnclosedTagError)
    assert unclosed_tcb_tree.errs[0].open_tag == "<tcb>"
    assert unclosed_tcb_tree.errs[0].pos == len("before")

    unclosed_cf_case = """<tcb><cf path="unclosed">no end tag</tcb>"""
    unclosed_cf_tree, _ = ParseResult.parse(unclosed_cf_case)
    assert unclosed_cf_tree.reassemble() == unclosed_cf_case
    tcb_only = [c for c in unclosed_cf_tree.children if isinstance(c, TCB)]
    assert len(tcb_only) == 1
    assert not any(isinstance(c, CF) for c in tcb_only[0].children)
    assert len(unclosed_cf_tree.errs) == 1
    assert isinstance(unclosed_cf_tree.errs[0], UnclosedTagError)
    assert unclosed_cf_tree.errs[0].open_tag == '<cf path="unclosed">'
    assert unclosed_cf_tree.errs[0].pos == len("<tcb>")

    multi_unclosed = """a<tcb>x<cf path="first">1<tcb>y"""
    multi_err_tree, _ = ParseResult.parse(multi_unclosed)
    assert multi_err_tree.reassemble() == multi_unclosed
    assert not any(isinstance(c, (TCB, CF)) for c in multi_err_tree.children)
    assert [(e.open_tag, e.pos) for e in multi_err_tree.errs] == [
        ('<cf path="first">', 7),
        ("<tcb>", 1),
        ("<tcb>", 25),
    ]

    expected_doc_path = "doc.md"
    cf_input = f"""outer<tcb>hi<cf path="{expected_doc_path}">body</cf>bye</tcb>end"""
    cf_tree, _ = ParseResult.parse(cf_input)
    assert cf_tree.reassemble() == cf_input
    assert cf_tree.errs == []
    tcb_nodes = [c for c in cf_tree.children if isinstance(c, TCB)]
    assert len(tcb_nodes) == 1
    assert tcb_nodes[0].children[0] == "hi"
    assert tcb_nodes[0].children[-1] == "bye"
    cf_nodes = [c for c in tcb_nodes[0].children if isinstance(c, CF)]
    assert len(cf_nodes) == 1
    assert cf_nodes[0].path == expected_doc_path
    assert cf_nodes[0].tag_attrs == (expected_doc_path,)
    assert cf_nodes[0].children == ["body"]
    assert CF.path == "$path"
    print("ATTR OK (single):", cf_nodes[0].path, "->", cf_nodes[0].tag_attrs)

    df_input = """<tcb>pre<df path="old/file.py" />post</tcb>"""
    df_tree, _ = ParseResult.parse(df_input)
    assert df_tree.reassemble() == df_input
    assert df_tree.errs == []
    df_tcb = [c for c in df_tree.children if isinstance(c, TCB)][0]
    df_nodes = [c for c in df_tcb.children if isinstance(c, DF)]
    assert len(df_nodes) == 1
    assert df_nodes[0].path == "old/file.py"
    assert df_nodes[0].tag_attrs == ("old/file.py",)
    assert df_nodes[0].children == []
    assert DF.path == "$path"
    print("ATTR OK (self-closing DF):", df_nodes[0].path, "->", df_nodes[0].tag_attrs)

    empty_input = """<tcb><cf path=""></cf></tcb>"""
    empty_tree, _ = ParseResult.parse(empty_input)
    assert empty_tree.reassemble() == empty_input
    assert empty_tree.errs == []
    empty_tcb = [c for c in empty_tree.children if isinstance(c, TCB)][0]
    empty_cf = [c for c in empty_tcb.children if isinstance(c, CF)][0]
    assert empty_cf.path == ""
    assert empty_cf.tag_attrs == ("",)
    assert empty_cf.children == []
    print("ATTR OK (empty):", repr(empty_cf.path))

    p1, p2 = "p1", "p2"
    multi_input = f"""<tcb><cf path="{p1}">first</cf>mid<cf path="{p2}">second</cf></tcb>"""
    multi_cf, _ = ParseResult.parse(multi_input)
    assert multi_cf.reassemble() == multi_input
    assert multi_cf.errs == []
    multi_tcb = [c for c in multi_cf.children if isinstance(c, TCB)][0]
    multi_cf_nodes = [c for c in multi_tcb.children if isinstance(c, CF)]
    assert [n.path for n in multi_cf_nodes] == [p1, p2]
    assert [(n.tag_attrs, n.children) for n in multi_cf_nodes] == [
        ((p1,), ["first"]),
        ((p2,), ["second"]),
    ]
    print("ATTR OK (multi):", [n.path for n in multi_cf_nodes])

    bare_input = """<tcb><cf>bare</cf></tcb>"""
    bare_cf, _ = ParseResult.parse(bare_input)
    assert bare_cf.reassemble() == bare_input
    assert bare_cf.errs == []
    bare_tcb = [c for c in bare_cf.children if isinstance(c, TCB)][0]
    assert not any(isinstance(c, CF) for c in bare_tcb.children)
    assert "".join(c for c in bare_tcb.children if isinstance(c, str)) == "<cf>bare</cf>"

    outside_input = """<cf path="outside">outside</cf>"""
    outside_cf, _ = ParseResult.parse(outside_input)
    assert outside_cf.reassemble() == outside_input
    assert outside_cf.errs == []
    assert not any(isinstance(c, CF) for c in outside_cf.children)

    class PairTag(Parser):
        OPEN = ('<pair k="', '$k', '" v="', '$v', '">')
        CLOSE = ("</pair>",)
        k = "$k"
        v = "$v"

    matched_k, matched_v = "color", "blue"
    args = PairTag.match_pattern("OPEN", f'<pair k="{matched_k}" v="{matched_v}">rest')
    assert args == (matched_k, matched_v)
    node = PairTag(["inner"], tag_attrs=args)
    assert node.k == matched_k
    assert node.v == matched_v
    assert node.reassemble() == f'<pair k="{matched_k}" v="{matched_v}">inner</pair>'
    print("ATTR OK (multi-slot):", node.k, node.v)

    assert CF.match_pattern("OPEN", '<cf path="abc">rest') == ("abc",)
    assert CF.build_pattern("OPEN", ("abc",)) == '<cf path="abc">'
    assert CF.match_pattern("CLOSE", "</cf>rest") == ()
    assert CF.build_pattern("CLOSE", ()) == "</cf>"


if __name__ == "__main__":
    test()