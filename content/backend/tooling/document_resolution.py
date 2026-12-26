"""Resolving a document-family edit to a file and a region.

One resolver, two callers. ``ExecutorServiceImpl`` uses it on the ``/api/ingest``
path, where domain and prompt arrive as arguments; the ``section_edit`` MCP tool
uses it on the channel, where they arrive from the bound request context. Both
need the same answer and, more than that, the same refusal text — a model that
is told a section does not exist must be told the same thing either way, so the
strings live here and nowhere else.

Moved verbatim from ``ExecutorServiceImpl._resolve_document_edit``, which keeps
its own name and signature and delegates here.

Resolution, not path handling. ``e.File.path`` is already fully tokenized when a
``MultiDocResolver`` declares it, so no repository prefixing is applied: the
resolved path is what the write is handed.
"""

from __future__ import annotations

from typing import Any

from backend.core import entities as e
from backend.render_pipeline.content_shaper import (
    PromptContentShaper,
    SectionGeometryError,
)

# Module-level: the shaper holds no per-call state, and constructing one per
# resolution would put a second identity behind the same offsets.
_SHAPER = PromptContentShaper()


def _collect_sources(
    domain: e.Domain | None, prompt: e.Prompt | None
) -> list[list[e.Resolver]]:
    """The resolver lists to walk, in the order the render declares them."""
    sources: list[list[e.Resolver]] = []
    if prompt.render.inherit_domain:
        sources.append(domain.resolvers)
    sources.append(prompt.render.resolvers)
    return sources


def resolve_document_edit(
    tool_name: str,
    doc_name: str,
    section: str | None,
    domain: e.Domain | None,
    prompt: e.Prompt | None,
) -> tuple[str | None, e.File | None]:
    """The file a document edit targets, or the refusal.

    ``(None, File)`` on success, ``(error_string, None)`` on every refusal. A
    string first element is always a sentence the model can act on.

    ``section`` of None selects a whole-document target — one whose
    truncation spec is absent — and that case is part of this contract even
    though only ``doc_edit`` reaches it today.
    """
    if domain is None or prompt is None:
        return f"{tool_name} '{doc_name}': no domain/prompt context", None

    matches: list[e.File] = []
    for resolvers in _collect_sources(domain, prompt):
        for res in resolvers:
            if isinstance(res, e.MultiDocResolver):
                for f in res.files.files:
                    if f.name == doc_name:
                        matches.append(f)
    if not matches:
        return f"{tool_name} '{doc_name}': no matching MultiDocResolver file", None

    if section is None:
        whole = [f for f in matches if f.truncation_spec is None]
        if not whole:
            return (
                f"{tool_name} '{doc_name}': no whole-document target — every '{doc_name}' entry "
                f"declares a truncation spec; use section_edit",
                None,
            )
        return None, whole[0]

    sectioned = [
        f for f in matches
        if f.truncation_spec is not None and f.truncation_spec.section == section
    ]
    if not sectioned:
        declared = sorted({
            f.truncation_spec.section
            for f in matches
            if f.truncation_spec is not None
        })
        if declared:
            return (
                f"{tool_name} '{doc_name}': section '{section}' does not match any declared section "
                f"for '{doc_name}' (declared: {', '.join(declared)})",
                None,
            )
        return f"{tool_name} '{doc_name}': '{doc_name}' declares no sections", None
    if len(sectioned) > 1:
        return (
            f"{tool_name} '{doc_name}': ambiguous target ({len(sectioned)} matches for section '{section}')",
            None,
        )
    return None, sectioned[0]


def region_offsets(raw: str, spec: e.TruncationSpec) -> tuple[int, int] | str:
    """The half-open region a spec selects, or the geometry error as text.

    Returns the ``SectionGeometryError`` message as a string rather than letting
    it escape: every caller here answers a model, and a refusal is a sentence,
    not an exception crossing a channel boundary.
    """
    try:
        return _SHAPER.section_offsets(raw, spec)
    except SectionGeometryError as ex:
        return str(ex)


def splice(raw: str, start: int, end: int, content: str) -> str:
    """``content`` replacing ``raw[start:end]``, one trailing newline added.

    The newline is the executor's existing convention: a section body is stored
    terminated, so a caller supplies text and not the terminator. Empty content
    stays empty rather than becoming a lone newline, which is how clearing a
    section is expressed.
    """
    new = content + "\n" if content else content
    return raw[:start] + new + raw[end:]


__all__ = ["resolve_document_edit", "region_offsets", "splice", "SectionGeometryError", "Any"]