"""Markdown handling for description fields.

Descriptions are stored as markdown (typically written in org mode and
converted with pandoc). They are rendered to HTML for the UI and embedded as
markdown in LLM work packages. In both places the description's headings are
shifted so its shallowest heading lands at a level chosen by the host, since a
description written with a top-level "# Heading" must not compete with the
page title or the package's own sections.

Raw HTML in descriptions is not rendered (it shows as text), and markdown-it
refuses javascript:/vbscript:/file: link targets, so rendered output is safe to
insert into pages.
"""
import re
from typing import Optional

from markdown_it import MarkdownIt
from markdown_it.token import Token

_MD = MarkdownIt("commonmark", {"html": False, "breaks": True}).enable(["table", "strikethrough"])

_ATX_RE = re.compile(r"^( {0,3})(#{1,6})(?=\s|$)")


def _heading_opens(tokens: list[Token]) -> list[Token]:
    return [t for t in tokens if t.type == "heading_open"]


def _delta(tokens: list[Token], top_level: int) -> int:
    levels = [int(t.tag[1]) for t in _heading_opens(tokens)]
    return top_level - min(levels) if levels else 0


def render_markdown(text: Optional[str], top_level: int = 3) -> str:
    """Render markdown to an HTML fragment, with headings shifted so the
    shallowest one becomes <h{top_level}> (capped at h6)."""
    if not text or not text.strip():
        return ""
    tokens = _MD.parse(text)
    delta = _delta(tokens, top_level)
    if delta:
        for t in tokens:
            if t.type in ("heading_open", "heading_close"):
                t.tag = f"h{min(6, max(1, int(t.tag[1]) + delta))}"
    return _MD.renderer.render(tokens, _MD.options, {})


def shift_headings(text: Optional[str], top_level: int) -> str:
    """Rewrite markdown so its shallowest heading is at top_level (capped at 6).
    Setext (underlined) headings are converted to ATX (#) form."""
    if not text:
        return ""
    text = text.replace("\r\n", "\n")
    lines = text.split("\n")
    tokens = _MD.parse(text)
    delta = _delta(tokens, top_level)
    heading_tokens = [(t, tokens[i + 1]) for i, t in enumerate(tokens) if t.type == "heading_open"]
    # bottom-up so earlier line numbers stay valid
    for opener, inline in reversed(heading_tokens):
        if opener.map is None:
            continue
        start, end = opener.map
        level = min(6, max(1, int(opener.tag[1]) + delta))
        if opener.markup.startswith("#"):
            lines[start] = _ATX_RE.sub(lambda m: m.group(1) + "#" * level, lines[start], count=1)
        else:
            lines[start:end] = ["#" * level + " " + inline.content.replace("\n", " ")]
    return "\n".join(lines)


def markdown_summary(text: Optional[str], length: int = 160) -> str:
    """Plain-text one-line summary of markdown, for list views."""
    if not text:
        return ""
    parts = []
    for t in _MD.parse(text):
        if t.type == "inline" and t.children:
            words = "".join(c.content if c.type in ("text", "code_inline") else " "
                            for c in t.children
                            if c.type in ("text", "code_inline", "softbreak", "hardbreak"))
            words = " ".join(words.split())
            if words:
                parts.append(words)
    summary = " · ".join(parts)
    return summary if len(summary) <= length else summary[:length - 1].rstrip() + "…"


class ConversionError(Exception):
    """User-reportable: pandoc is missing or rejected the input."""


def _pandoc(text: str, src: str, dst: str) -> str:
    import shutil
    import subprocess
    if shutil.which("pandoc") is None:
        raise ConversionError("pandoc is not installed (needed to convert org mode)")
    result = subprocess.run(["pandoc", "-f", src, "-t", dst, "--wrap=none"],
                            input=text, capture_output=True, text=True)
    if result.returncode != 0:
        raise ConversionError(f"pandoc failed: {result.stderr.strip()}")
    return result.stdout


def org_to_markdown(text: str) -> str:
    """Convert org mode text to GitHub-flavored markdown, unwrapped."""
    return _pandoc(text, "org", "gfm")


def markdown_to_org(text: str) -> str:
    return _pandoc(text, "gfm", "org")


def drop_title(text: str) -> str:
    """Remove a heading if it is the first thing in the markdown, e.g. an org
    subtree's headline when the subtree body becomes an item's description."""
    tokens = _MD.parse(text.replace("\r\n", "\n"))
    first = next((t for t in tokens if t.block and t.nesting >= 0), None)
    if first is None or first.type != "heading_open" or first.map is None:
        return text
    lines = text.replace("\r\n", "\n").split("\n")
    return "\n".join(lines[first.map[1]:]).lstrip("\n")
