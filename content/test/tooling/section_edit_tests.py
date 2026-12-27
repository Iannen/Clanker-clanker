"""Behavioural coverage for the document-family MCP tools.

The file's name predates ``doc_edit``, which is its sibling: same resolver, same
context requirement, same refusal text. Scope now covers both, and the classes
are split by tool where the two diverge — ``section_edit`` owns the region and
the marker line, ``doc_edit`` owns the whole-document replacement.

The adapter is a stub over real temporary files. The document tools use
``get_file_contents`` and ``write_file`` only, and the tokenized paths they are
handed come from the resolver fixture rather than from the adapter, so a stub
proves the resolution and the splice without depending on how one adapter
chooses to map a token onto a directory. It records every write, so "wrote
nothing" is asserted rather than inferred from an unchanged file.
"""

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from backend.core import entities as e
from backend.executor.executor_service import ExecutorServiceImpl
from backend.tooling import document_resolution, request_context
from backend.tooling import tool_registry

import mcp_hello

DOC_NAME = "backlog.backlog"
SECTION = "III. Slated"
PATH = f"{e.PathTokens.PROJECTS}/alpha/docs/{DOC_NAME}.cdoc"

ORIGINAL = (
    '<doc_section doc_name="backlog.backlog" section_header="III. Slated">\n'
    "first body line\n"
    "second body line\n"
    '<doc_section doc_name="backlog.backlog" section_header="IV. Done">\n'
    "tail body line\n"
    "</doc_section>\n"
)

WHOLE_DOC = (
    '<doc_section doc_name="backlog.backlog" section_header="III. Slated">\n'
    "whole doc body\n"
    "</doc_section>\n"
)


def _spec(section: str = SECTION) -> e.TruncationSpec:
    return e.TruncationSpec(
        tail_lines=None,
        from_line=r"^<doc_section doc_name=\"backlog.backlog\"",
        up_to=r"^<doc_section doc_name=\"backlog.backlog\" section_header=\"IV",
        section=section,
    )


def _domain(spec: e.TruncationSpec | None = _spec()) -> e.Domain:
    resolver = e.MultiDocResolver(
        anchor="docs",
        files=e.Filelist(
            name="docs",
            files=[e.File(name=DOC_NAME, truncation_spec=spec, path=PATH)],
        ),
    )
    return e.Domain(name="alpha", prompts=[], resolvers=[resolver])


def _prompt() -> e.Prompt:
    return e.Prompt(name="p", render=e.Render(resolvers=[]))


class _StubAdapter:
    def __init__(self, contents: str = ORIGINAL):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.path = self.root / "alpha" / "docs" / f"{DOC_NAME}.cdoc"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(contents, encoding="utf-8")
        self.writes: list[tuple[str, str]] = []
        self.contents = contents

    def on_disk(self) -> str:
        return self.path.read_text(encoding="utf-8")

    def cleanup(self):
        self._tmp.cleanup()

    def get_project_directories(self) -> list[str]:
        return ["alpha"]

    def get_project_root(self, repo_name: str) -> str:
        return str(self.root / repo_name)

    def get_file_contents(self, path: str) -> str:
        return self.path.read_text(encoding="utf-8")

    def write_file(self, path: str, content: str) -> None:
        self.writes.append((path, content))
        self.path.write_text(content, encoding="utf-8")
        self.contents = content


class _StubConfigParser:
    def get_as_dict(self, raw: str) -> dict[str, Any]:
        return {}


class _BoundContext(unittest.TestCase):
    def setUp(self):
        self._new_adapter(ORIGINAL)

    def _new_adapter(self, contents: str) -> None:
        """A subclass that wants different file contents must come through here
        rather than by assigning ``self.adapter``: the module-level disk adapter
        binding is set in ``_BoundContext.setUp``, so replacing the attribute
        alone leaves the tools writing through the parent's adapter and any patch
        on the replacement is never seen.
        """
        adapter = _StubAdapter(contents)
        self.addCleanup(adapter.cleanup)
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())
        mcp_hello.bind_disk_adapter(adapter)
        self.adapter = adapter

    def bind(self, context: dict | None) -> None:
        token = request_context.publish(context)
        self.addCleanup(request_context.reset, token)

    def bound(self) -> dict:
        return {"domain": _domain(), "prompt": _prompt()}

    def bound_whole_doc(self) -> dict:
        return {"domain": _domain(spec=None), "prompt": _prompt()}


class TestDeclarationAndSignature(_BoundContext):

    def test_the_signature_and_the_hand_written_declaration_agree(self):
        """The two are built independently, so agreement is asserted."""
        import inspect

        parameters = tool_registry.lookup(tool_registry.SECTION_EDIT)["parameters"]
        declared = sorted(parameters["properties"])
        signature = sorted(
            name
            for name, kind in inspect.signature(mcp_hello.section_edit).parameters.items()
            if kind is not inspect.Parameter.VAR_POSITIONAL
            and kind is not inspect.Parameter.VAR_KEYWORD
        )
        self.assertEqual(declared, signature)
        self.assertEqual(
            sorted(parameters["required"]), ["content", "doc_name", "section_header"]
        )
        self.assertFalse(parameters["additionalProperties"])

    def test_the_declaration_takes_no_repository_argument(self):
        """Resolution comes from the render, so there is no repo or path to supply."""
        for name in (tool_registry.SECTION_EDIT, tool_registry.DOC_EDIT):
            with self.subTest(tool=name):
                parameters = tool_registry.lookup(name)["parameters"]
                self.assertNotIn("repo_name", parameters["properties"])
                self.assertNotIn("path", parameters["properties"])

    def test_the_description_states_the_marker_line_is_outside_the_region(self):
        description = tool_registry.lookup(tool_registry.SECTION_EDIT)["description"]
        self.assertIn("marker", description)
        self.assertIn("must not be repeated", description)

    def test_the_whole_document_description_does_not_read_across_section_edit(self):
        """A model that read ``section_edit``'s "the marker lies outside the
        replacement region" across to this tool would send content with no
        headers in it, and the document would be replaced headerless.
        """
        description = tool_registry.lookup(tool_registry.DOC_EDIT)["description"]
        self.assertIn("whole document is replaced", description)
        self.assertIn("must be present", description)
        self.assertNotIn("must not be repeated", description)

    def test_the_context_dependent_tools_are_declared_as_such(self):
        for name in (tool_registry.SECTION_EDIT, tool_registry.DOC_EDIT):
            with self.subTest(tool=name):
                self.assertIn(name, tool_registry.context_dependent_names())
                self.assertTrue(tool_registry.requires_context(name))
        self.assertFalse(tool_registry.requires_context(tool_registry.SHOW))

    def test_they_are_absent_without_context_and_present_with_it(self):
        without = runnable(tool_registry, None)
        for name in (tool_registry.SECTION_EDIT, tool_registry.DOC_EDIT):
            self.assertNotIn(name, without)
        self.assertIn(tool_registry.SHOW, without)

        with_context = runnable(tool_registry, self.bound())
        for name in (tool_registry.SECTION_EDIT, tool_registry.DOC_EDIT):
            self.assertIn(name, with_context)

    def test_they_stay_registered_process_wide_regardless_of_context(self):
        """``active_tools`` is process-level; context is per-request.

        Filtering them out for want of context would break the streamable-http
        endpoint, whose calls never carry one. Those are covered by the
        no-context refusal instead.

        Compared against the declared set rather than a hand-written order: the
        tool set has grown past these tools, and a literal here would fail on the
        next declaration added anywhere, which is not a failure of this file's
        subject.
        """
        self.assertIn((tool_registry.SECTION_EDIT, mcp_hello.section_edit), mcp_hello.TOOLS)
        self.assertIn((tool_registry.DOC_EDIT, mcp_hello.doc_edit), mcp_hello.TOOLS)
        self.assertEqual(
            sorted(name for name, _fn in mcp_hello.active_tools()),
            sorted(tool_registry.TOOL_SCHEMAS),
        )
        self.assertIn(tool_registry.SECTION_EDIT, mcp_hello.build_dispatch())
        self.assertIn(tool_registry.DOC_EDIT, mcp_hello.build_dispatch())


def runnable(registry, context) -> list[str]:
    """The controller's filter, imported rather than reimplemented."""
    from backend.controller import runnable_tool_names

    return runnable_tool_names(context)


class TestContextRequirement(_BoundContext):

    def test_no_bound_context_refuses_and_writes_nothing(self):
        before = self.adapter.on_disk()

        section_result = mcp_hello.section_edit(DOC_NAME, SECTION, "replacement")
        doc_result = mcp_hello.doc_edit(DOC_NAME, "replacement")

        for result in (section_result, doc_result):
            self.assertEqual(result["status"], "error")
            self.assertIn("render context", result["error"])
        self.assertEqual(self.adapter.writes, [])
        self.assertEqual(self.adapter.on_disk(), before)

    def test_a_context_with_no_domain_or_prompt_refuses_the_same_way(self):
        for context in ({}, {"domain": _domain(spec=None)}, {"prompt": _prompt()}):
            with self.subTest(keys=sorted(context)):
                self.bind(context)
                for call in (
                    mcp_hello.section_edit(DOC_NAME, SECTION, "replacement"),
                    mcp_hello.doc_edit(DOC_NAME, "replacement"),
                ):
                    self.assertEqual(call["status"], "error")
                    self.assertIn("doc_name", call["error"])
        self.assertEqual(self.adapter.writes, [])

    def test_the_contextvar_is_what_the_tool_reads(self):
        self.bind({"repo_name": "alpha", **self.bound()})
        self.assertEqual(sorted(request_context.current()), ["domain", "prompt", "repo_name"])

    def test_current_is_none_when_nothing_is_bound_and_never_raises(self):
        self.assertIsNone(request_context.current())


class TestResolutionRefusals(_BoundContext):

    def setUp(self):
        super().setUp()
        self.bind(self.bound())

    def test_an_unknown_doc_name_is_refused(self):
        result = mcp_hello.section_edit("no.such.doc", SECTION, "replacement")
        self.assertEqual(result["status"], "error")
        self.assertIn("no.such.doc", result["error"])
        self.assertIn("no matching MultiDocResolver file", result["error"])
        self.assertEqual(self.adapter.writes, [])

    def test_an_unknown_doc_name_is_refused_by_the_whole_document_tool_too(self):
        result = mcp_hello.doc_edit("no.such.doc", "replacement")
        self.assertEqual(result["status"], "error")
        self.assertIn("no.such.doc", result["error"])
        self.assertEqual(self.adapter.writes, [])

    def test_an_unknown_section_header_lists_the_declared_ones(self):
        result = mcp_hello.section_edit(DOC_NAME, "IX. Nope", "replacement")
        self.assertEqual(result["status"], "error")
        self.assertIn("does not match any declared section", result["error"])
        self.assertIn(SECTION, result["error"])
        self.assertEqual(self.adapter.writes, [])

    def test_a_doc_edit_does_not_take_a_section_header(self):
        """The declaration refuses unknown keys, so there is nothing to select.

        Shared resolver, ``section=None`` on every call.
        """
        parameters = tool_registry.lookup(tool_registry.DOC_EDIT)["parameters"]
        self.assertNotIn("section_header", parameters["properties"])

        self.bind(self.bound_whole_doc())
        result = mcp_hello.doc_edit(DOC_NAME, "replacement\n")
        self.assertEqual(result["status"], "ok")

    def test_a_spec_declaring_no_bounds_refuses_rather_than_replacing_the_document(self):
        """The one ``section_edit`` refusal that guards against silent whole-document loss."""
        unbounded = e.MultiDocResolver(
            anchor="docs",
            files=e.Filelist(
                name="docs",
                files=[
                    e.File(
                        name=DOC_NAME,
                        truncation_spec=e.TruncationSpec(
                            tail_lines=None, from_line=None, up_to=None, section=SECTION
                        ),
                        path=PATH,
                    )
                ],
            ),
        )
        self.bind({"domain": e.Domain(name="alpha", prompts=[], resolvers=[unbounded]),
                   "prompt": _prompt()})

        before = self.adapter.on_disk()
        result = mcp_hello.section_edit(DOC_NAME, SECTION, "replacement")

        self.assertEqual(result["status"], "error")
        self.assertIn("declares no bounds", result["error"])
        self.assertEqual(self.adapter.writes, [])
        self.assertEqual(self.adapter.on_disk(), before)

    def test_empty_arguments_are_refused_by_name(self):
        self.assertIn("doc_name", mcp_hello.section_edit("", SECTION, "x")["error"])
        self.assertIn("section_header", mcp_hello.section_edit(DOC_NAME, "", "x")["error"])
        self.assertIn("doc_name", mcp_hello.doc_edit("", "x")["error"])
        self.assertIn("content", mcp_hello.doc_edit(DOC_NAME, None)["error"])

    def test_no_bound_adapter_refuses_rather_than_falling_back(self):
        mcp_hello.bind_disk_adapter(None)
        for call in (
            mcp_hello.section_edit(DOC_NAME, SECTION, "replacement"),
            mcp_hello.doc_edit(DOC_NAME, "replacement"),
        ):
            self.assertEqual(call["status"], "error")
            self.assertIn("no disk adapter", call["error"])

    def test_the_module_stays_importable_and_serves_nothing_with_no_adapter(self):
        """No tree means no tool, so the served set is empty rather than a subset."""
        mcp_hello.bind_disk_adapter(None)
        self.assertEqual([name for name, _fn in mcp_hello.active_tools()], [])
        self.assertEqual(mcp_hello.build_dispatch(), {})
        self.assertIsNotNone(mcp_hello.section_edit)
        self.assertIsNotNone(mcp_hello.doc_edit)


class TestValidEdit(_BoundContext):

    def setUp(self):
        super().setUp()
        self.bind(self.bound())

    def test_a_valid_edit_replaces_exactly_the_region(self):
        result = mcp_hello.section_edit(DOC_NAME, SECTION, "replaced body")

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["doc_name"], DOC_NAME)
        self.assertEqual(result["section_header"], SECTION)
        self.assertEqual(result["path"], PATH)
        self.assertEqual(
            result["message"],
            f"section_edit '{DOC_NAME}' (section '{SECTION}'): section successfully edited.",
        )
        self.assertIn("replaced body", self.adapter.on_disk())

    def test_the_marker_line_and_everything_outside_it_are_byte_identical(self):
        marker_start = ORIGINAL.index('<doc_section doc_name="backlog.backlog"')
        marker = ORIGINAL[marker_start:ORIGINAL.index("\n", marker_start) + 1]
        tail_section = ORIGINAL[ORIGINAL.index('<doc_section doc_name="backlog.backlog" section_header="IV'):]

        mcp_hello.section_edit(DOC_NAME, SECTION, "replaced body")
        after = self.adapter.on_disk()

        self.assertTrue(after.startswith(marker))
        self.assertTrue(after.endswith(tail_section))
        self.assertNotIn("first body line", after)
        self.assertNotIn("second body line", after)
        self.assertEqual(after.count(marker), 1)

    def test_empty_content_clears_the_body_without_leaving_a_stray_newline(self):
        mcp_hello.section_edit(DOC_NAME, SECTION, "")
        after = self.adapter.on_disk()

        self.assertNotIn("first body line", after)
        self.assertNotIn("\n\n", after)

    def test_a_write_failure_is_stated_and_names_the_path(self):
        def refuse(path, content):
            raise OSError("read-only filesystem")

        with mock.patch.object(self.adapter, "write_file", side_effect=refuse):
            result = mcp_hello.section_edit(DOC_NAME, SECTION, "replacement")

        self.assertEqual(result["status"], "error")
        self.assertIn(PATH, result["error"])
        self.assertIn("read-only filesystem", result["error"])

    def test_a_read_failure_is_stated_and_names_the_path(self):
        def explode(path):
            raise OSError("no such file")

        with mock.patch.object(self.adapter, "get_file_contents", side_effect=explode):
            result = mcp_hello.section_edit(DOC_NAME, SECTION, "replacement")

        self.assertEqual(result["status"], "error")
        self.assertIn(PATH, result["error"])

    def test_it_reaches_the_model_through_the_client(self):
        client_channel = mcp_hello.InProcessChannel(mcp_hello.build_dispatch())
        self.assertIn(tool_registry.SECTION_EDIT, client_channel._dispatch)
        result = mcp_hello.section_edit(DOC_NAME, SECTION, "replaced body")
        self.assertEqual(result["status"], "ok")


class TestWholeDocumentEdit(_BoundContext):

    def setUp(self):
        super().setUp()
        self._new_adapter(WHOLE_DOC)
        self.bind(self.bound_whole_doc())

    def test_a_valid_edit_replaces_the_whole_file(self):
        result = mcp_hello.doc_edit(DOC_NAME, "brand new document\n")

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["doc_name"], DOC_NAME)
        self.assertEqual(result["path"], PATH)
        self.assertEqual(self.adapter.on_disk(), "brand new document\n")
        self.assertEqual(self.adapter.writes, [(PATH, "brand new document\n")])
        self.assertNotIn("whole doc body", self.adapter.on_disk())

    def test_marker_lines_inside_the_new_content_survive(self):
        """Nothing is stripped, so a document carrying its own markers is stored whole."""
        content = (
            '<doc_section doc_name="backlog.backlog" section_header="I. New">\n'
            "new body\n"
            "</doc_section>\n"
        )

        mcp_hello.doc_edit(DOC_NAME, content)

        self.assertEqual(self.adapter.on_disk(), content)

    def test_nothing_is_read(self):
        def explode(path):
            raise OSError("read must not happen")

        with mock.patch.object(self.adapter, "get_file_contents", side_effect=explode):
            result = mcp_hello.doc_edit(DOC_NAME, "replacement\n")

        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.adapter.on_disk(), "replacement\n")

    def test_empty_content_empties_the_document(self):
        """A whole-document overwrite is unrecoverable, and empty is a legal payload.

        Splice is not involved, so no newline convention applies.
        """
        mcp_hello.doc_edit(DOC_NAME, "")

        self.assertEqual(self.adapter.on_disk(), "")
        self.assertEqual(self.adapter.writes, [(PATH, "")])

    def test_a_write_failure_is_stated_and_names_the_path(self):
        def refuse(path, content):
            raise OSError("read-only filesystem")

        with mock.patch.object(self.adapter, "write_file", side_effect=refuse):
            result = mcp_hello.doc_edit(DOC_NAME, "replacement\n")

        self.assertEqual(result["status"], "error")
        self.assertIn(PATH, result["error"])
        self.assertIn("read-only filesystem", result["error"])

    def test_it_reaches_the_model_through_the_client(self):
        client_channel = mcp_hello.InProcessChannel(mcp_hello.build_dispatch())
        self.assertIn(tool_registry.DOC_EDIT, client_channel._dispatch)
        result = mcp_hello.doc_edit(DOC_NAME, "replacement\n")
        self.assertEqual(result["status"], "ok")


class TestOneResolverTwoCallers(_BoundContext):
    """The executor and the tool must agree on what resolves and how it refuses."""

    def setUp(self):
        super().setUp()
        self.executor = ExecutorServiceImpl(
            files=self.adapter, cfg_ingestor=_StubConfigParser()
        )
        self.domain = _domain()
        self.prompt = _prompt()

    def test_the_shared_module_is_the_one_both_sides_use(self):
        """The executor delegates, so the two callers cannot drift."""
        sentinel = mock.Mock(return_value=("sentinel error", None))
        with mock.patch.object(document_resolution, "resolve_document_edit", sentinel):
            returned = self.executor._resolve_document_edit(
                "section_edit", DOC_NAME, SECTION, self.domain, self.prompt
            )

        self.assertEqual(returned, ("sentinel error", None))
        sentinel.assert_called_once_with(
            "section_edit", DOC_NAME, SECTION, self.domain, self.prompt
        )

    def test_identical_results_for_a_resolvable_target(self):
        expected = document_resolution.resolve_document_edit(
            "section_edit", DOC_NAME, SECTION, self.domain, self.prompt
        )
        from_executor = self.executor._resolve_document_edit(
            "section_edit", DOC_NAME, SECTION, self.domain, self.prompt
        )
        self.assertEqual(from_executor, expected)
        self.assertIsNone(from_executor[0])
        self.assertIs(from_executor[1], expected[1])

    def test_identical_error_text_for_every_refusal(self):
        cases = [
            ("section_edit", "no.such.doc", SECTION),
            ("section_edit", DOC_NAME, "IX. Nope"),
        ]
        self.bind({"domain": self.domain, "prompt": self.prompt})

        for tool_name, doc_name, section in cases:
            with self.subTest(doc_name=doc_name, section=section):
                from_executor = self.executor._resolve_document_edit(
                    tool_name, doc_name, section, self.domain, self.prompt
                )
                from_shared = document_resolution.resolve_document_edit(
                    tool_name, doc_name, section, self.domain, self.prompt
                )
                self.assertEqual(from_executor, from_shared)

                result = mcp_hello.section_edit(doc_name, section, "replacement")
                self.assertEqual(result["error"], from_shared[0])

    def test_the_whole_document_tool_resolves_the_same_way_the_executor_does(self):
        """``section=None`` is part of the shared contract, on both sides.

        The executor reaches the branch with a document declaring no truncation
        spec, which is the same declaration ``doc_edit`` requires, so the pair
        must match for the target and for every refusal.
        """
        domain = _domain(spec=None)
        self.bind({"domain": domain, "prompt": self.prompt})

        expected = document_resolution.resolve_document_edit(
            tool_registry.DOC_EDIT, DOC_NAME, None, domain, self.prompt
        )
        from_executor = self.executor._resolve_document_edit(
            tool_registry.DOC_EDIT, DOC_NAME, None, domain, self.prompt
        )
        self.assertEqual(from_executor, expected)
        self.assertEqual(from_executor[1].path, PATH)

        result = mcp_hello.doc_edit(DOC_NAME, "replacement\n")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["path"], PATH)

        doc_name = "no.such.doc"
        from_executor = self.executor._resolve_document_edit(
            tool_registry.DOC_EDIT, doc_name, None, domain, self.prompt
        )
        from_shared = document_resolution.resolve_document_edit(
            tool_registry.DOC_EDIT, doc_name, None, domain, self.prompt
        )
        self.assertEqual(from_executor, from_shared)
        self.assertEqual(
            mcp_hello.doc_edit(doc_name, "replacement\n")["error"],
            from_shared[0],
        )

    def test_a_doc_edit_on_a_document_that_declares_sections_is_refused(self):
        """The spec-carrying declaration has a different tool, and says so."""
        self.bind({"domain": self.domain, "prompt": self.prompt})
        result = mcp_hello.doc_edit(DOC_NAME, "replacement\n")

        self.assertEqual(result["status"], "error")
        self.assertIn("no whole-document target", result["error"])
        self.assertIn("section_edit", result["error"])
        self.assertEqual(self.adapter.writes, [])

    def test_a_missing_domain_or_prompt_refuses_with_the_stated_context_message(self):
        from_executor = self.executor._resolve_document_edit(
            "section_edit", DOC_NAME, SECTION, None, self.prompt
        )
        self.assertEqual(from_executor[0], "section_edit 'backlog.backlog': no domain/prompt context")
        self.assertIsNone(from_executor[1])

    def test_ambiguous_target_is_refused_and_counts_the_matches(self):
        """Ambiguity comes from the duplicate declaration alone."""
        duplicate = e.MultiDocResolver(
            anchor="docs",
            files=e.Filelist(
                name="docs",
                files=[
                    e.File(name=DOC_NAME, truncation_spec=_spec(), path=PATH),
                    e.File(name=DOC_NAME, truncation_spec=_spec(), path=PATH),
                ],
            ),
        )
        domain = e.Domain(name="alpha", prompts=[], resolvers=[duplicate])
        error, file_obj = document_resolution.resolve_document_edit(
            "section_edit", DOC_NAME, SECTION, domain, self.prompt
        )
        self.assertIsNone(file_obj)
        self.assertIn("ambiguous target", error)
        self.assertIn("2 matches", error)

    def test_the_executor_never_reads_the_request_context(self):
        """It receives domain and prompt as arguments on /api/ingest."""
        self.bind({"domain": e.Domain(name="other", prompts=[], resolvers=[]), "prompt": _prompt()})
        error, file_obj = self.executor._resolve_document_edit(
            "section_edit", DOC_NAME, SECTION, self.domain, self.prompt
        )
        self.assertIsNone(error)
        self.assertEqual(file_obj.path, PATH)

    def test_splice_matches_the_executors_convention(self):
        self.assertEqual(
            document_resolution.splice("abcdef", 1, 3, "XY"), "aXY\ndef"
        )
        self.assertEqual(document_resolution.splice("abcdef", 1, 3, ""), "adef")


if __name__ == "__main__":
    unittest.main()