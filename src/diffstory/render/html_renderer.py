"""Self-contained offline interactive HTML renderer with strict XSS-safe JSON embedding."""

from __future__ import annotations

import html
import json
from pathlib import Path

from diffstory.models import ReviewStory
from diffstory.render.markdown_renderer import render_markdown

_TEMPLATE_PATH = Path(__file__).parent / "templates" / "report.html"


def _safe_embed_json(data: object) -> str:
    """Serialize JSON safely for embedding inside `<script type='application/json'>`.

    Escapes `<`, `>`, `&`, U+2028, and U+2029 so no payload (including `</script>`)
    can ever break out of the script element.
    """
    raw = json.dumps(data, ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_html(
    story: ReviewStory,
    *,
    gui_context: dict[str, object] | None = None,
) -> str:
    """Render a zero-external-dependency, offline-ready interactive HTML report.

    When `gui_context` is provided (from `diffstory ui`), the same template unlocks
    interactive repository/branch switching, live re-analysis, visual settings, and PR posting.
    """
    template = _TEMPLATE_PATH.read_text(encoding="utf-8")
    payload = story.model_dump(mode="json")
    payload["pr_markdown"] = render_markdown(story)
    if gui_context is not None:
        payload["gui_context"] = gui_context
    safe_json = _safe_embed_json(payload)
    safe_title = html.escape(f"DiffStory — {story.repo_name} ({story.diff_spec})", quote=True)
    html_lang = "zh-CN" if story.lang.lower().startswith("zh") else "en"
    return (
        template.replace("__DIFFSTORY_LANG__", html_lang)
        .replace("__DIFFSTORY_TITLE__", safe_title)
        .replace("__DIFFSTORY_DATA__", safe_json)
    )
