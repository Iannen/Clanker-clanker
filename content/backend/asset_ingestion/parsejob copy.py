#!/usr/bin/env -S python3 -B

class EndToken:
    pass

class NoMatch:pass
class UnclosedTagError: pass

class Parser:
    transitions = []
    root = False

    def __init__(self, children):
        self.children = children

    def reassemble(self) -> str:
        open_tag = getattr(self.__class__, "OPEN", "")
        close_tag = getattr(self.__class__, "CLOSE", "")
        parts = [open_tag]
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            elif isinstance(child, Parser):
                parts.append(child.reassemble())
        parts.append(close_tag)
        return "".join(parts)

    @classmethod
    def open_tag(cls, text):
        if cls.root:
            return True, text
        open_tok = getattr(cls, "OPEN", None)
        if open_tok and text.startswith(open_tok):
            return True, text[len(open_tok):]
        return False, text

    @classmethod
    def end_tag(cls, text):
        close_tok = getattr(cls, "CLOSE", None)
        if close_tok and text.startswith(close_tok):
            return EndToken(), text[len(close_tok):]

        return NoMatch(), text

    @classmethod
    def parse(cls, original):
        if cls.root:
            text = original
        else:
            hasOpenTag, remainder = cls.open_tag(original)
            if not hasOpenTag:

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
                    #i just advance. it becomes a silent error for now
                    text_acc += text[:1]
                    text = text[1:]
                case EndToken():
                    children.append(text_acc)
                    return cls(children), rem
                case NoMatch():
                    text_acc += text[:1]
                    text = text[1:]

        if cls.root:
            children.append(text_acc)
            return cls(children)
        else:
            return UnclosedTagError(), original



class CF(Parser):
    OPEN = "<cf>"
    CLOSE = "</cf>"    

class TCB(Parser):
    OPEN = "<tcb>"
    CLOSE = "</tcb>"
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
    ]

    for case in cases:
        parser = ParseResult.parse(case)
        output = parser.reassemble()
        print("IN :", case)
        print("OUT:", output)
        assert output == case, f"Mismatch:\n  IN : {case}\n  OUT: {output}"
        print("-" * 40)

    # Sanity checks on parsed tree structure and CF nodes
    cf_tree = ParseResult.parse("""outer<tcb>hi<cf>body</cf>bye</tcb>end""")
    assert cf_tree.reassemble() == """outer<tcb>hi<cf>body</cf>bye</tcb>end"""
    tcb_nodes = [c for c in cf_tree.children if isinstance(c, TCB)]
    assert len(tcb_nodes) == 1
    cf_nodes = [c for c in tcb_nodes[0].children if isinstance(c, CF)]
    assert len(cf_nodes) == 1
    assert cf_nodes[0].children == ["body"]

    # CF outside TCB should NOT be parsed as CF (TCB is the only root transition)
    outside_cf = ParseResult.parse("""<cf>outside</cf>""")
    assert outside_cf.reassemble() == """<cf>outside</cf>"""
    assert not any(isinstance(c, CF) for c in outside_cf.children)

    # Current behavior check: <cf path="hello"> stays plain text while OPEN == "<cf>"
    attr_cf = ParseResult.parse("""<tcb><cf path="hello">fcontent</cf></tcb>""")
    assert attr_cf.reassemble() == """<tcb><cf path="hello">fcontent</cf></tcb>"""
    attr_tcb = [c for c in attr_cf.children if isinstance(c, TCB)][0]
    assert not any(isinstance(c, CF) for c in attr_tcb.children)


if __name__ == "__main__":
    test()