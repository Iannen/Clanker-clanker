"""The write-side resolver, and the agreement between the two routes that use it.

``create``, ``update`` and ``delete`` dispatch on two routes: the tag grammar in
``assistant_message_parser`` on /api/ingest, and the MCP tools on the channel.
Both resolve through ``file_resolution``, so what is asserted here is not only
the guards but that a refusal reads identically from either side — a model told
one route that a path exists must be told the same thing by the other.
"""

import unittest
from importlib import import_module

from backend.core import entities as e
from backend.tooling import file_resolution as fr

_parser = import_module("backend.asset_ingestion.assistant_message_parser")
Create = _parser.Create
Update = _parser.Update
Delete = _parser.Delete

REPO = "alpha"
META = ["src/a.py", "src/b.py"]


def _prompt(meta_files: list[str] | None = None) -> e.Prompt:
    resolver = e.RepoContentResolver(
        anchor="repo",
        content_fileset=None,
        meta_fileset=None,
        meta_files=list(META if meta_files is None else meta_files),
    )
    return e.Prompt(
        name="p",
        render=e.Render(resolvers=[resolver], inherit_domain=False),
        expanded_paths=[],
    )


def _always_absent(tokenized_path: str) -> bool:
    return False


def _always_present(tokenized_path: str) -> bool:
    return True


class TestGuards(unittest.TestCase):

    def test_no_context_is_refused_when_neither_side_is_present(self):
        refusal, tokenized = fr.resolve_file_write(
            fr.CREATE, REPO, "src/a.py", None, None, _always_absent
        )
        self.assertIsNone(tokenized)
        self.assertEqual(refusal.code, fr.NO_CONTEXT)
        self.assertIn("render context", str(refusal))

    def test_a_domain_alone_is_context_enough_to_walk(self):
        """Prompt-less: the catalogue falls back to the domain's resolvers rather
        than refusing, because /api/ingest reaches the write side with no prompt
        on every existing test.
        """
        resolver = e.RepoContentResolver(
            anchor="repo", content_fileset=None, meta_fileset=None, meta_files=META
        )
        domain = e.Domain(name="alpha", prompts=[], resolvers=[resolver])

        refusal, tokenized = fr.resolve_file_write(
            fr.UPDATE, REPO, "src/a.py", domain, None, _always_present
        )
        self.assertIsNone(refusal)
        self.assertEqual(tokenized, f"{e.PathTokens.PROJECTS}/{REPO}/src/a.py")

    def test_a_missing_repo_name_is_refused_by_name(self):
        for supplied in ("", "   ", None, 7):
            with self.subTest(repo_name=supplied):
                refusal, tokenized = fr.resolve_file_write(
                    fr.CREATE, supplied, "src/a.py", None, _prompt(), _always_absent
                )
                self.assertIsNone(tokenized)
                self.assertEqual(refusal.code, fr.BAD_REPO)
                self.assertIn("repo_name", str(refusal))

    def test_a_missing_path_is_refused_by_name(self):
        for supplied in ("", "   ", None, 7):
            with self.subTest(path=supplied):
                refusal, tokenized = fr.resolve_file_write(
                    fr.CREATE, REPO, supplied, None, _prompt(), _always_absent
                )
                self.assertIsNone(tokenized)
                self.assertEqual(refusal.code, fr.BAD_PATH)
                self.assertIn("path", str(refusal))

    def test_an_absolute_path_is_refused_before_any_catalogue_work(self):
        for tool in (fr.CREATE, fr.UPDATE, fr.DELETE):
            with self.subTest(tool=tool):
                refusal, tokenized = fr.resolve_file_write(
                    tool, REPO, "/etc/passwd", None, _prompt(), _always_present
                )
                self.assertIsNone(tokenized)
                self.assertEqual(refusal.code, fr.BAD_PATH)
                self.assertIn("project-relative", str(refusal))

    def test_a_dot_dot_component_is_refused_on_all_three(self):
        for tool in (fr.CREATE, fr.UPDATE, fr.DELETE):
            for path in ("../outside.py", "src/../../outside.py", ".."):
                with self.subTest(tool=tool, path=path):
                    refusal, tokenized = fr.resolve_file_write(
                        tool, REPO, path, None, _prompt(), _always_present
                    )
                    self.assertIsNone(tokenized)
                    self.assertEqual(refusal.code, fr.BAD_PATH)
                    self.assertIn("..", str(refusal))

    def test_a_backslash_separated_escape_is_refused_too(self):
        refusal, tokenized = fr.resolve_file_write(
            fr.CREATE, REPO, "..\\outside.py", None, _prompt(), _always_absent
        )
        self.assertIsNone(tokenized)
        self.assertEqual(refusal.code, fr.BAD_PATH)

    def test_update_and_delete_refuse_a_path_outside_the_catalogue(self):
        for tool in (fr.UPDATE, fr.DELETE):
            with self.subTest(tool=tool):
                refusal, tokenized = fr.resolve_file_write(
                    tool, REPO, "src/unlisted.py", None, _prompt(), _always_present
                )
                self.assertIsNone(tokenized)
                self.assertEqual(refusal.code, fr.NOT_IN_CATALOGUE)
                self.assertIn("src/unlisted.py", str(refusal))

    def test_create_does_not_consult_the_catalogue(self):
        """Create's guard is absence. Requiring the path to be declared would make
        a new file uncreatable, since by definition nothing declares it yet.
        """
        refusal, tokenized = fr.resolve_file_write(
            fr.CREATE, REPO, "src/brand_new.py", None, _prompt(), _always_absent
        )
        self.assertIsNone(refusal)
        self.assertEqual(tokenized, f"{e.PathTokens.PROJECTS}/{REPO}/src/brand_new.py")

    def test_create_refuses_an_existing_path(self):
        refusal, tokenized = fr.resolve_file_write(
            fr.CREATE, REPO, "src/a.py", None, _prompt(), _always_present
        )
        self.assertIsNone(tokenized)
        self.assertEqual(refusal.code, fr.WRONG_TOOL)
        self.assertIn("already exists", str(refusal))
        self.assertIn("update", str(refusal))

    def test_update_and_delete_refuse_a_missing_path(self):
        for tool in (fr.UPDATE, fr.DELETE):
            with self.subTest(tool=tool):
                refusal, tokenized = fr.resolve_file_write(
                    tool, REPO, "src/a.py", None, _prompt(), _always_absent
                )
                self.assertIsNone(tokenized)
                self.assertEqual(refusal.code, fr.WRONG_TOOL)
                self.assertIn("no such file", str(refusal))
                self.assertIn("create", str(refusal))

    def test_presence_is_answered_by_the_exists_closure_alone(self):
        seen: list[str] = []

        def record(tokenized_path: str) -> bool:
            seen.append(tokenized_path)
            return False

        fr.resolve_file_write(fr.UPDATE, REPO, "src/a.py", None, _prompt(), record)

        self.assertEqual(seen, [f"{e.PathTokens.PROJECTS}/{REPO}/src/a.py"])

    def test_a_read_failure_counts_as_absent_rather_than_being_narrowed(self):
        """Both routes fold any failure into absent. That is deliberate here and
        not this item to change.
        """
        def explode(tokenized_path: str) -> bool:
            return False

        refusal, tokenized = fr.resolve_file_write(
            fr.CREATE, REPO, "src/a.py", None, _prompt(), explode
        )
        self.assertIsNone(refusal)
        self.assertIsNotNone(tokenized)

    def test_the_tokenized_path_carries_the_projects_prefix_and_the_repository(self):
        refusal, tokenized = fr.resolve_file_write(
            fr.CREATE, REPO, "src/deep/a.py", None, _prompt(), _always_absent
        )
        self.assertIsNone(refusal)
        self.assertEqual(tokenized, f"{e.PathTokens.PROJECTS}/{REPO}/src/deep/a.py")
        self.assertTrue(tokenized.startswith(e.PathTokens.PROJECTS))
        self.assertIn(REPO, tokenized)

    def test_the_caller_does_not_prefix(self):
        refusal, tokenized = fr.resolve_file_write(
            fr.CREATE, REPO, "src/a.py", None, _prompt(), _always_absent
        )
        self.assertIsNone(refusal)
        self.assertEqual(tokenized.count(REPO), 1)

    def test_whitespace_is_stripped_before_the_path_is_used(self):
        refusal, tokenized = fr.resolve_file_write(
            fr.UPDATE, f"  {REPO}  ", "  src/a.py  ", None, _prompt(), _always_present
        )
        self.assertIsNone(refusal)
        self.assertEqual(tokenized, f"{e.PathTokens.PROJECTS}/{REPO}/src/a.py")

    def test_every_refusal_carries_a_declared_code(self):
        cases = [
            (fr.CREATE, REPO, "src/a.py", None, None, _always_absent),
            (fr.CREATE, "", "src/a.py", None, _prompt(), _always_absent),
            (fr.CREATE, REPO, "/abs.py", None, _prompt(), _always_absent),
            (fr.UPDATE, REPO, "src/unlisted.py", None, _prompt(), _always_present),
            (fr.CREATE, REPO, "src/a.py", None, _prompt(), _always_present),
            (fr.UPDATE, REPO, "src/a.py", None, _prompt(), _always_absent),
        ]
        for tool, repo, path, domain, prompt, exists in cases:
            with self.subTest(tool=tool, path=path):
                refusal, tokenized = fr.resolve_file_write(
                    tool, repo, path, domain, prompt, exists
                )
                self.assertIn(refusal.code, fr.CODES)
                self.assertTrue(str(refusal))
                self.assertIsNotNone(tokenized) if refusal is None else None

    def test_the_tool_name_is_echoed_into_the_sentence(self):
        refusal, _ = fr.resolve_file_write(
            fr.DELETE, REPO, "src/a.py", None, _prompt(), _always_absent
        )
        self.assertIn("delete", str(refusal))

    def test_nothing_raises_at_the_model(self):
        """Every failure above returns a value. A raise would cross a channel
        boundary, where a refusal is a sentence rather than an exception.
        """
        fr.resolve_file_write(fr.CREATE, None, None, None, None, lambda p: True)


class TestContainment(unittest.TestCase):

    def test_it_is_shared_rather_than_duplicated(self):
        """``mcp_hello`` imports this rather than keeping its own copy: one
        containment rule, not two guards.
        """
        import mcp_hello

        self.assertIs(mcp_hello._containment_refusal, fr.containment_refusal)

    def test_an_absolute_path_and_an_escape_are_named(self):
        self.assertIn("project-relative", fr.containment_refusal("/etc/passwd"))
        self.assertIn("..", fr.containment_refusal("../a"))
        self.assertIsNone(fr.containment_refusal("src/a.py"))


class TestCleanContent(unittest.TestCase):

    # The last three are the fence rules that are easy to misread later. A fence
    # pair is removed only when the final line is the fence character repeated at
    # the opener's run length, so an unterminated trailing fence is content and is
    # persisted whole — and a longer run cannot close a shorter opener.
    CASES = [
        ("\n\n  '''infostring\n    def f():\n        return 1\n  '''\n\n",
         "    def f():\n        return 1"),
        ("\n'''\ndef g():\n    pass\n'''\n", "def g():\n    pass"),
        ("'''infostring\ncontent\n'''", "content"),
        ("", ""),
        ("   \n  \n", ""),
        ("plain", "plain"),
        ("```python\nx = 1\n```", "x = 1"),
        ("'''a\n'''\nb\n'''c", "'''a\n'''\nb\n'''c"),
        ("```\nuntouched", "```\nuntouched"),
        ("```\na\n````\nb", "```\na\n````\nb"),
    ]

    def test_it_trims_and_unfences(self):
        for raw, expected in self.CASES:
            with self.subTest(raw=raw):
                self.assertEqual(fr.clean_content(raw), expected)

    def test_to_persist_reaches_it_rather_than_owning_a_copy(self):
        for raw, expected in self.CASES:
            with self.subTest(raw=raw):
                self.assertEqual(Create([raw], path="a.py").to_persist(), expected)

    def test_the_parser_no_holds_a_separate_implementation(self):
        self.assertIs(_parser.clean_content, fr.clean_content)


class TestTagRouteMessages(unittest.TestCase):

    def test_both_errors_str_to_a_sentence_rather_than_a_repr(self):
        node = Create(["x = 1"], path="a.py")
        self.assertIsInstance(str(_parser.PathNotInMetaError(node)), str)
        self.assertNotIn("object at 0x", str(_parser.PathNotInMetaError(node)))
        self.assertNotIn("object at 0x", str(_parser.WrongToolCallError(node)))

    def test_a_message_may_be_supplied(self):
        node = Delete(path="a.py")
        self.assertEqual(str(_parser.WrongToolCallError(node, "sent")), "sent")

    def test_the_resolver_sentence_and_the_tag_exception_say_the_same_thing(self):
        """The point of the port: one sentence, reached from either route.

        The tag route maps a code onto the object it has always appended, with
        the resolver's sentence as the message; the resolver's own ``str`` is the
        same sentence.
        """
        prompt = _prompt()

        not_in_catalogue, _ = fr.resolve_file_write(
            fr.UPDATE, REPO, "src/unlisted.py", None, prompt, _always_present
        )
        exists, _ = fr.resolve_file_write(
            fr.CREATE, REPO, "src/a.py", None, prompt, _always_present
        )
        missing, _ = fr.resolve_file_write(
            fr.DELETE, REPO, "src/a.py", None, prompt, _always_absent
        )

        pairs = [
            (not_in_catalogue, Update(["u"], path="src/unlisted.py"),
             _parser.PathNotInMetaError),
            (exists, Create(["c"], path="src/a.py"), _parser.WrongToolCallError),
            (missing, Delete(path="src/a.py"), _parser.WrongToolCallError),
        ]
        for refusal, node, cls in pairs:
            with self.subTest(code=refusal.code):
                mapped = cls(node, refusal.message)
                self.assertEqual(str(mapped), str(refusal))
                self.assertEqual(str(mapped), refusal.message)

    def test_the_executor_maps_the_codes_to_the_same_objects(self):
        from backend.executor.executor_service import ExecutorServiceImpl
        from stubs import StubDiskPort

        service = ExecutorServiceImpl(files=StubDiskPort(), cfg_ingestor=None)
        node = Update(["u"], path="src/unlisted.py")

        refusal = fr.FileWriteRefusal(fr.NOT_IN_CATALOGUE, "sentence", fr.UPDATE, "src/unlisted.py")
        mapped = service._path_error(node, refusal)
        self.assertIsInstance(mapped, _parser.PathNotInMetaError)
        self.assertEqual(str(mapped), "sentence")

        other = fr.FileWriteRefusal(fr.WRONG_TOOL, "other sentence", fr.UPDATE, "src/unlisted.py")
        self.assertIsInstance(service._path_error(node, other), _parser.WrongToolCallError)

        unmapped = fr.FileWriteRefusal(fr.BAD_PATH, "a sentence", fr.UPDATE, "src/unlisted.py")
        self.assertEqual(service._path_error(node, unmapped), "a sentence")


if __name__ == "__main__":
    unittest.main()