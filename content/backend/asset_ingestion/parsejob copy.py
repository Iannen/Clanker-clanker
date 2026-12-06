#!/usr/bin/env -S python3 -B

import re

class EndToken:
    pass

class NoMatch:pass
class UnclosedTagError: pass

class Parser:
    transitions = []
    root = False
    tag_attrs = ()

    def __init__(self, children, tag_attrs=()):
        self.children = children
        self.tag_attrs = tag_attrs
        self._bind_slot_attrs()

    def _bind_slot_attrs(self):
        slots = {
            val: name
            for name, val in self.__class__.__dict__.items()
            if isinstance(val, str) and val.startswith("$")
        }
        open_parts = getattr(self.__class__, "OPEN", ())
        if isinstance(open_parts, (tuple, list)):
            ordered_markers = [p for p in open_parts if isinstance(p, str) and p.startswith("$")]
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
    def open_tag(cls, text):
        if cls.root:
            return (), text
        args = cls.match_pattern("OPEN", text)
        if args is None:
            return None, text
        matched_len = len(cls.build_pattern("OPEN", args))
        return args, text[matched_len:]

    @classmethod
    def end_tag(cls, text):
        args = cls.match_pattern("CLOSE", text)
        if args is None:
            return NoMatch(), text
        matched_len = len(cls.build_pattern("CLOSE", args))
        return EndToken(), text[matched_len:]

    @classmethod
    def parse(cls, original):
        open_args = ()
        if cls.root:
            text = original
        else:
            open_args, remainder = cls.open_tag(original)
            if open_args is None:

                return NoMatch(), original
            text = remainder

        children = []
        text_acc = ""
        funcs = [t.parse for t in cls.transitions]
        end_tag = getattr(cls, "end_tag", None)
        if callable(end_tag):
            funcs.append(end_tag)

        while text:
            result = NoMatch()
            rem = text
            for func in funcs:
                result, rem = func(text)
                if isinstance(result, (Parser, EndToken)):
                    break

            match result:
                case Parser():
                    children.append(text_acc)
                    text_acc = ""
                    children.append(result)
                    text = rem
                case UnclosedTagError():
                    text_acc += text[:1]
                    text = text[1:]
                case EndToken():
                    children.append(text_acc)
                    return cls(children, tag_attrs=open_args), rem
                case NoMatch():
                    text_acc += text[:1]
                    text = text[1:]

        if cls.root:
            children.append(text_acc)
            return cls(children)
        else:
            return UnclosedTagError(), original


class CF(Parser):
    OPEN = ('<cf path="', '$path', '">')
    CLOSE = ("</cf>",)
    path = "$path"

class TCB(Parser):
    OPEN = ("<tcb>",)
    CLOSE = ("</tcb>",)
    transitions = [CF]

class ParseResult(Parser):
    root = True
    transitions = [TCB]


def test():
    cases = [
        """prose<tcb>prose</tcb>prose""",
        """prose<tcb>prose<cf path="hello">fcontent</cf>prose</tcb>prose""",
        """start<tcb>one</tcb>mid<tcb>two</tcb>end""",
        """before<tcb></tcb>after""",
        """just plain prose with no tags""",
        """before<tcb>unclosed content without closing tag""",
        """<tcb><cf path="a">one</cf><cf path="b">two</cf></tcb>""",
        """<tcb><cf path="empty"></cf></tcb>""",
        """<tcb><cf path="unclosed">no end tag</tcb>""",
    ]

    for case in cases:
        parser = ParseResult.parse(case)
        output = parser.reassemble()
        print("IN :", case)
        print("OUT:", output)
        assert output == case, f"Mismatch:\n  IN : {case}\n  OUT: {output}"
        print("-" * 40)

    # Single CF node inside TCB with attribute capture
    expected_doc_path = "doc.md"
    cf_tree = ParseResult.parse(f"""outer<tcb>hi<cf path="{expected_doc_path}">body</cf>bye</tcb>end""")
    assert cf_tree.reassemble() == f"""outer<tcb>hi<cf path="{expected_doc_path}">body</cf>bye</tcb>end"""
    tcb_nodes = [c for c in cf_tree.children if isinstance(c, TCB)]
    assert len(tcb_nodes) == 1
    cf_nodes = [c for c in tcb_nodes[0].children if isinstance(c, CF)]
    assert len(cf_nodes) == 1
    assert cf_nodes[0].path == expected_doc_path
    assert cf_nodes[0].tag_attrs == (expected_doc_path,)
    assert cf_nodes[0].children == ["body"]
    assert CF.path == "$path"
    print("ATTR OK (single):", cf_nodes[0].path, "->", cf_nodes[0].tag_attrs)

    # Empty attribute value
    empty_tree = ParseResult.parse("""<tcb><cf path=""></cf></tcb>""")
    empty_tcb = [c for c in empty_tree.children if isinstance(c, TCB)][0]
    empty_cf = [c for c in empty_tcb.children if isinstance(c, CF)][0]
    assert empty_cf.path == ""
    assert empty_cf.tag_attrs == ("",)
    print("ATTR OK (empty):", repr(empty_cf.path))

    # Multiple CF siblings keep independent attributes and tag_attrs
    p1, p2 = "p1", "p2"
    multi_cf = ParseResult.parse(f"""<tcb><cf path="{p1}">first</cf>mid<cf path="{p2}">second</cf></tcb>""")
    assert multi_cf.reassemble() == f"""<tcb><cf path="{p1}">first</cf>mid<cf path="{p2}">second</cf></tcb>"""
    multi_tcb = [c for c in multi_cf.children if isinstance(c, TCB)][0]
    multi_cf_nodes = [c for c in multi_tcb.children if isinstance(c, CF)]
    assert [n.path for n in multi_cf_nodes] == [p1, p2]
    assert [(n.tag_attrs, n.children) for n in multi_cf_nodes] == [
        ((p1,), ["first"]),
        ((p2,), ["second"]),
    ]
    print("ATTR OK (multi):", [n.path for n in multi_cf_nodes])

    # Bare <cf> without path attribute no longer matches CF
    bare_cf = ParseResult.parse("""<tcb><cf>bare</cf></tcb>""")
    assert bare_cf.reassemble() == """<tcb><cf>bare</cf></tcb>"""
    bare_tcb = [c for c in bare_cf.children if isinstance(c, TCB)][0]
    assert not any(isinstance(c, CF) for c in bare_tcb.children)

    # CF outside TCB should NOT be parsed as CF (TCB is the only root transition)
    outside_cf = ParseResult.parse("""<cf path="outside">outside</cf>""")
    assert outside_cf.reassemble() == """<cf path="outside">outside</cf>"""
    assert not any(isinstance(c, CF) for c in outside_cf.children)

    # Multi-slot tag using $marker binding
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

    # Direct pattern helpers
    assert CF.match_pattern("OPEN", '<cf path="abc">rest') == ("abc",)
    assert CF.build_pattern("OPEN", ("abc",)) == '<cf path="abc">'
    assert CF.match_pattern("CLOSE", "</cf>rest") == ()
    assert CF.build_pattern("CLOSE", ()) == "</cf>"

if __name__ == "__main__":
    test()