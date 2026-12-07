"""Jinja filters used by DPM templates.

Routers call install_filters(server.templates) when created, so any host
server (DPMServer or an embedding app such as VBoss) gets them without extra
setup. Installing more than once is harmless.
"""
from markupsafe import Markup

from dpm.markdown_text import markdown_summary, render_markdown


def _markdown(text, top_level: int = 3) -> Markup:
    # render_markdown escapes raw HTML and rejects unsafe link schemes
    return Markup(render_markdown(text, top_level=top_level))


def install_filters(templates) -> None:
    filters = templates.env.filters
    filters["markdown"] = _markdown
    filters["md_summary"] = markdown_summary
