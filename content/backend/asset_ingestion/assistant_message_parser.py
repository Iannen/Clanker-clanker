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
        return f"Unclosed {self.open_tag}"


class PathNotInMetaError:
    def __init__(self, node):
        self.node = node


class WrongToolCallError:
    def __init__(self, node):
        self.node = node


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
            while start < len(seq) and seq[start].strip() == "":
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


class DocEdit(Parser):
    TAG = "doc_edit"
    OPEN = ('<{TAG} doc_name="', '$doc_name', '">')
    CLOSE = ('</{TAG} doc_name="', '$doc_name', '">')
    doc_name = "$doc_name"


class SectionEdit(Parser):
    """Section-targeted document edit. Disjoint from DocEdit: the literal
    '" section_header="' part cannot be matched by DocEdit's single-capture pattern,
    since a capture may not contain a quote character."""
    TAG = "section_edit"
    OPEN = ('<{TAG} doc_name="', '$doc_name', '" section_header="', '$section_header', '">')
    CLOSE = ('</{TAG} doc_name="', '$doc_name', '" section_header="', '$section_header', '">')
    doc_name = "$doc_name"
    section_header = "$section_header"


class RunTests(Parser):
    TAG = "run_tests"
    SELF_CLOSING = ('<{TAG}/>')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.test_output = ""
        self.executed = False
        self.test_cmd = ""


class GitReadNode(Parser):
    """Shared result surface for the read-side git nodes.

    A node, not a value type: the executor fills these in after the tag has been
    parsed, so the parse tree carries the outcome the way RunTests carries its
    test output. Nothing here participates in matching — the class declares no
    TAG, so __init_subclass__ leaves its tag attributes as None and it is never
    placed in transitions. Concrete subclasses are what the parser matches.
    """

    git_tool: str = "git_read"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.executed = False
        self.git_result = None
        self.error: str | None = None
        self.hint: str | None = None
        self.busy = False


class GitStatus(GitReadNode):
    """Repository state. No attributes: there is nothing for the model to vary."""
    TAG = "git_status"
    git_tool = "git_status"
    SELF_CLOSING = ('<{TAG}/>')


class GitBranches(GitReadNode):
    """Local branch names. An empty prefix lists every branch: the slot machinery
    gives each tag one fixed attribute shape, so optionality is expressed as a
    value convention rather than as a second tag."""
    TAG = "git_branches"
    git_tool = "git_branches"
    SELF_CLOSING = ('<{TAG} prefix="', '$prefix', '"/>')
    prefix = "$prefix"


class GitDiff(GitReadNode):
    """Compare two refs. patch is an attribute rather than a second tag: the
    shape stays one definition and the documentation surface stays one entry.

    The attribute is always present in the tag shape — the slot machinery gives
    every tag one fixed attribute list, so optionality is a value convention, not a
    way of leaving the attribute out. Accepted values are 'true' (full patch),
    'false', and the empty string, which the executor reads the same way as 'false'.
    Whitespace around a value is stripped before the check. Anything else is
    rejected by the executor rather than silently read as false.

    This is the contract the executor's guard in _dispatch_git_read enforces, and
    the Tools: entry in plan-mode.mode_instruction states to the model. The three
    must not drift; if the guard changes, both of those change with it."""
    TAG = "git_diff"
    git_tool = "git_diff"
    SELF_CLOSING = ('<{TAG} base="', '$base', '" target="', '$target', '" patch="', '$patch', '"/>')
    base = "$base"
    target = "$target"
    patch = "$patch"


class GitCanMerge(GitReadNode):
    """Predict whether a merge would conflict. Prediction only — it applies nothing."""
    TAG = "git_can_merge"
    git_tool = "git_can_merge"
    SELF_CLOSING = ('<{TAG} child="', '$child', '" parent="', '$parent', '"/>')
    child = "$child"
    parent = "$parent"


class GitCanRebase(GitReadNode):
    """Predict whether a rebase would conflict. Prediction only — it applies nothing."""
    TAG = "git_can_rebase"
    git_tool = "git_can_rebase"
    SELF_CLOSING = ('<{TAG} child="', '$child', '" parent="', '$parent', '"/>')
    child = "$child"
    parent = "$parent"


class ToolCalls(Parser):
    TAG = "tool_calls"
    OPEN = ('<{TAG} num_calls="', '$num_calls', '">')
    CLOSE = ('</{TAG} num_calls="', '$num_calls', '">')
    transitions = [
        Create, Update, Delete, Show, DocEdit, SectionEdit, RunTests,
        GitStatus, GitBranches, GitDiff, GitCanMerge, GitCanRebase,
    ]
    num_calls = "$num_calls"

    @classmethod
    def render_open_tag(cls, count: int) -> str:
        """Build the envelopment open tag for `count` children.

        Uses the class's own OPEN parts via build_pattern, so the rendered string
        is definitionally what the parser expects. Call sites that must emit this
        tag inside a body (or name it in prose without writing it) go through here
        rather than hardcoding the shape.
        """
        return cls.build_pattern("OPEN", (str(count),))

    @classmethod
    def render_close_tag(cls, count: int) -> str:
        """Build the envelopment close tag matching render_open_tag(count)."""
        return cls.build_pattern("CLOSE", {"$num_calls": str(count)})

    @classmethod
    def close_pattern_source(cls) -> str:
        """Regex source matching a close tag with any numeric child count.

        Derived from the class's own CLOSE parts, so a change to the tag shape
        cannot leave a consumer's matching pattern behind. The count slot becomes
        the single capture group, which must be group 1.
        """
        parts = getattr(cls, "CLOSE", None)
        if not parts:
            return ""
        if isinstance(parts, str):
            return re.escape(parts)

        out: list[str] = []
        for part in parts:
            if isinstance(part, str) and part.startswith("$"):
                out.append(r"(\d+)")
            elif isinstance(part, str):
                out.append(re.escape(part))
        return "".join(out)


class ParseResult(Parser):
    root = True
    transitions = [ToolCalls]

    @classmethod
    def from_text(cls, text: str) -> "ParseResult":
        tree, _ = super().parse(text)
        return tree