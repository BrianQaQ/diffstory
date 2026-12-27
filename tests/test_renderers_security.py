"""L5 Tests: HTML XSS security, offline self-containment, and Mermaid/Markdown sanitization."""

from __future__ import annotations

from diffstory.models import (
    GraphEdge,
    GraphEdgeKind,
    GraphNode,
    GraphNodeKind,
    ImpactGraph,
    ReviewStep,
    ReviewStory,
    RiskCategory,
    RiskItem,
    RiskSeverity,
    WalkthroughSnippet,
)
from diffstory.render.html_renderer import render_html
from diffstory.render.markdown_renderer import render_markdown, sanitize_mermaid_label


def _malicious_story() -> ReviewStory:
    evil_payload = '</script><img src=x onerror=alert("xss")>'
    tricky_path = 'src/weird (file) [v2] | "quoted".py'
    return ReviewStory(
        repo_name=f"demo-{evil_payload}",
        diff_spec="main..feat/xss",
        lang="en",
        tldr=f"Test TLDR {evil_payload}",
        stats={
            "active_files": 1,
            "noise_files": 0,
            "additions": 3,
            "deletions": 1,
            "symbol_changes": 1,
            "breaking_changes": 1,
            "risks_total": 1,
            "risks_high": 1,
            "steps": 1,
            "graph_nodes": 1,
            "graph_edges": 0,
        },
        graph=ImpactGraph(
            nodes=[
                GraphNode(
                    id=tricky_path,
                    label=tricky_path,
                    file_path=tricky_path,
                    kind=GraphNodeKind.CORE,
                    risk_level=RiskSeverity.HIGH,
                    step_index=1,
                )
            ],
            edges=[
                GraphEdge(
                    source=tricky_path,
                    target=tricky_path,
                    kind=GraphEdgeKind.CALLS,
                    label='calls fn(a | b) [x]',
                )
            ],
            reading_order=[tricky_path],
        ),
        risks=[
            RiskItem(
                id="R1",
                severity=RiskSeverity.HIGH,
                category=RiskCategory.BREAKING_SIGNATURE,
                title=f"Breaking {evil_payload}",
                description="Details",
                file_path=tricky_path,
                line=1,
            )
        ],
        steps=[
            ReviewStep(
                index=1,
                title="Core | Security Step",
                summary=evil_payload,
                why="Verify escaping",
                category="breaking",
                files=[tricky_path],
                symbols=["fn"],
                review_checkpoints=["Ensure escaping"],
                risk_ids=["R1"],
                snippets=[
                    WalkthroughSnippet(
                        file_path=tricky_path,
                        start_line=1,
                        end_line=3,
                        patch=f"+const x = '{evil_payload}';",
                    )
                ],
            )
        ],
    )


def test_html_renderer_escapes_script_breakout_and_has_no_external_cdn() -> None:
    html_out = render_html(_malicious_story())

    # Raw `</script><img` MUST NEVER appear unescaped in rendered HTML
    assert "</script><img" not in html_out
    assert "\\u003c/script\\u003e" in html_out

    # Self-contained offline check: no external script/stylesheet links and zero innerHTML
    assert "https://cdn" not in html_out
    assert "http://cdn" not in html_out
    assert "<script src=" not in html_out
    assert "innerHTML" not in html_out

    # Linear / Graphite monochrome workbench invariants (no AI gradient slop)
    assert "linear-gradient(" not in html_out
    assert "cmdk-dialog" in html_out
    assert "split-resizer" in html_out
    assert "computeWordDiff" in html_out
    assert "roundedOrthogonalPath" in html_out
    assert "computeDynamicDagColumns" in html_out
    assert "getComputedTextLength" in html_out
    assert "node-inspector" in html_out
    assert "high-risk-strip" in html_out
    assert "copyPrMarkdown" in html_out
    assert "syncStepDoneFromFiles" in html_out
    assert "syncHashFromState" in html_out
    assert "exportSvg" in html_out
    assert "exportPng" in html_out
    assert "multiSpanBusPath" in html_out
    assert "pendingLabelPills" in html_out
    assert "minimap-vp" in html_out
    assert "updateMinimapViewport" in html_out
    assert "help-backdrop" in html_out
    assert "prefers-color-scheme" in html_out
    assert "savePrefs" in html_out
    assert "aria-label" in html_out
    assert "allItems" in html_out
    assert '<html lang="en"' in html_out
    assert "detectSyntaxMode" in html_out
    assert "diff-search-input" in html_out
    assert "fold-all-btn" in html_out
    assert "rail-toggle-btn" in html_out
    assert "updateScrollSpy" in html_out
    assert "diff-budget-note" in html_out
    assert "refreshSingleFileBlock" in html_out
    assert "syncLightweightUiAfterProgress" in html_out
    assert "change-badge" in html_out
    assert "notes-backdrop" in html_out
    assert "buildReviewNotesMarkdown" in html_out
    assert "zero-hunk-banner" in html_out
    assert "backEdgeBusPath" in html_out
    assert "sameColumnArcPath" in html_out
    assert "diff-search-prev" in html_out
    assert "diff-search-next" in html_out
    assert "refreshSearchNavigation" in html_out
    assert "advanceBlockCommentState" in html_out
    assert "step-footer-bar" in html_out
    assert "rail-backdrop" in html_out
    assert "file-dir" in html_out
    assert "file-base" in html_out
    assert "fallbackExecCopy" in html_out
    assert "computeStoryFingerprint" in html_out
    assert "safeFileStem" in html_out
    assert "closeAllModals" in html_out
    assert "localizeSeverity" in html_out
    assert "localizeCategory" in html_out
    assert "localizeNoiseReason" in html_out
    assert "clear-notes-btn" in html_out
    assert "reset-progress-btn" in html_out
    assert "table-layout: fixed" in html_out
    assert "font-family: inherit" in html_out
    assert ":focus-visible" in html_out
    assert "appendRichText" in html_out
    assert "stripInlineTicks" in html_out
    assert "rt-code" in html_out
    assert "rt-danger" in html_out
    assert "rt-ext" in html_out

    # Guard against regression: `toggleHelp` must NEVER reference undefined `e.key`
    import re
    import xml.etree.ElementTree as ET

    m_toggle_help = re.search(r"function toggleHelp\(force\)\s*\{.*?\n      \}", html_out, re.S)
    assert m_toggle_help is not None
    assert "e.key" not in m_toggle_help.group(0)

    # Guard against regression: SVG export MUST sanitize double-quoted CSS vars (`--mono`) into valid XML
    assert '.replace(/"/g, "\'")' in html_out
    sample_mono = '"JetBrains Mono", "SF Mono", ui-monospace, monospace'
    sanitized_mono = sample_mono.replace('"', "'").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    standalone_svg = f'<svg xmlns="http://www.w3.org/2000/svg"><text font-family="{sanitized_mono}">Demo</text></svg>'
    parsed = ET.fromstring(standalone_svg)
    assert parsed.tag.endswith("svg")

    # Guard against regression: `focusFile` clears active diff search if target file is hidden
    m_focus = re.search(r"function focusFile\(filePath\)\s*\{.*?\n      \}", html_out, re.S)
    assert m_focus is not None
    assert "diffSearchQuery" in m_focus.group(0)

    # Guard against regression: Cmd+K renders rich text instead of raw backticks
    m_cmdk = re.search(r"function renderCmdkList\(\)\s*\{.*?\n      \}", html_out, re.S)
    assert m_cmdk is not None
    assert "appendRichText(titleSpan, it.title)" in m_cmdk.group(0)

    # Guard against regression: browser shortcut modifier guard, string-safe block comments, inspector focusFile
    assert "if (e.metaKey || e.ctrlKey || e.altKey) return;" in html_out
    assert "function findUnquotedBlockCommentOpen(" in html_out
    assert 'jumpBtn.addEventListener("click", () => focusFile(node.id))' in html_out

    # Guard against regression: hunk parser preserves `+++count;` and `----` lines inside hunks
    m_parse = re.search(r"function parsePatchRows\(patchText, maxLines\)\s*\{.*?\n      \}", html_out, re.S)
    assert m_parse is not None
    assert "let inHunk = false;" in m_parse.group(0)
    assert '!line.startsWith("+++")' not in m_parse.group(0)
    assert '!line.startsWith("---")' not in m_parse.group(0)

    # Guard against regression: hash deep-link restore/hashchange, mapWidth clamp, same-col bounds, note keys, timer cleanup
    assert "function clampMapPaneWidth(" in html_out
    assert "function scrollToRestoredHashTarget()" in html_out
    assert 'window.addEventListener("hashchange"' in html_out
    assert "naturalW = Math.max(naturalW, labelAnchorX + 76)" in html_out
    assert 'lineInp.addEventListener("keydown"' in html_out
    assert html_out.count("clearTimeout(diffSearchTimer)") >= 3

    # v0.2.0 3-tier menu hierarchy, IDE deep-links, guided stepper, and zero-CLI Live GUI controls
    for marker in (
        "export-menu",
        "view-menu",
        "rail-overview-card",
        "high-risk-only-btn",
        "step-prev-btn",
        "step-next-btn",
        "source-backdrop",
        "settings-backdrop",
        "verdict-backdrop",
        "function openInIde(",
        "function applyNewStory(",
        "function buildVerdictMarkdown()",
        "downloadOfflineHtml",
    ):
        assert marker in html_out

    # v0.3.0 Live Auto-Watch, Large-PR Module Clustering, and Outage Risk highlighting
    for marker in (
        "autowatch-btn",
        "map-cluster-btn",
        "function moduleBucketOf(",
        "function buildClusteredView(",
        "function toggleAutoWatch(",
        "function pollAutoWatchOnce(",
        "cmdToggleCluster",
        "API route contract changed",
        "Destructive DROP DDL",
    ):
        assert marker in html_out

    zh_story = _malicious_story()
    zh_story.lang = "zh"
    assert '<html lang="zh-CN"' in render_html(zh_story)


def test_github_action_and_release_workflows_are_valid_yaml() -> None:
    from pathlib import Path

    import yaml

    repo_root = Path(__file__).resolve().parent.parent
    action_path = repo_root / "action.yml"
    assert action_path.is_file()
    data = yaml.safe_load(action_path.read_text(encoding="utf-8"))
    assert data["runs"]["using"] == "composite"
    assert "base-ref" in data["inputs"]
    assert "fail-on" in data["inputs"]
    assert "post-comment" in data["inputs"]
    raw_action = action_path.read_text(encoding="utf-8")
    assert "--also-markdown" in raw_action
    assert "git cat-file -e" in raw_action
    assert "62000" in raw_action

    pypi_wf = yaml.safe_load((repo_root / ".github/workflows/publish-pypi.yml").read_text(encoding="utf-8"))
    assert pypi_wf["jobs"]["pypi-publish"]["permissions"]["id-token"] == "write"
    assert pypi_wf["jobs"]["pypi-publish"]["environment"]["name"] == "pypi"

    pages_wf = yaml.safe_load((repo_root / ".github/workflows/pages.yml").read_text(encoding="utf-8"))
    assert pages_wf["permissions"]["pages"] == "write"
    assert pages_wf["permissions"]["id-token"] == "write"


def test_public_live_demo_has_no_host_path_leak_or_xss(tmp_path: object) -> None:
    """Ensure published GitHub Pages `docs/index.html` is sanitized, offline-safe, and valid JS."""
    import re
    import shutil
    import subprocess
    from pathlib import Path

    assert isinstance(tmp_path, Path)
    demo_html_path = Path(__file__).resolve().parent.parent / "docs" / "index.html"
    assert demo_html_path.is_file()
    demo_html = demo_html_path.read_text(encoding="utf-8")
    assert "/Users/" not in demo_html
    assert "innerHTML" not in demo_html
    assert "https://cdn" not in demo_html
    assert '"gui_context"' not in demo_html
    assert "diffstory-live-demo" in demo_html
    assert "LegacyMcpBridge.java" in demo_html

    node_bin = shutil.which("node")
    if node_bin:
        scripts = re.findall(r"<script>(.*?)</script>", demo_html, re.S)
        assert scripts
        js_file = tmp_path / "demo_inline.js"
        js_file.write_text(scripts[-1], encoding="utf-8")
        proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"docs/index.html JS syntax error: {proc.stderr}"


def test_mermaid_and_markdown_table_sanitization() -> None:
    label = sanitize_mermaid_label('foo(bar) [baz] | "q" <script>;')
    for forbidden in ('"', "<", ">", "|", ";", "[", "]", "(", ")", "{", "}"):
        assert forbidden not in label

    md = render_markdown(_malicious_story())
    assert "```mermaid" in md
    assert "flowchart LR" in md

    # Every Markdown table row must not have unescaped `|` inside cell text
    table_rows = [line for line in md.splitlines() if line.startswith("| 1 |")]
    assert len(table_rows) == 1
    # Expected 4 columns => exactly 5 unescaped pipes
    row_without_escaped = table_rows[0].replace(r"\|", "")
    assert row_without_escaped.count("|") == 5


def test_mermaid_impact_direction_matches_html_graph() -> None:
    """Verify Mermaid flowchart flows left-to-right from core dependency -> downstream caller."""
    story = ReviewStory(
        repo_name="dir-test",
        diff_spec="main..HEAD",
        lang="zh",
        tldr="test",
        graph=ImpactGraph(
            nodes=[
                GraphNode(id="core.py", label="core.py", file_path="core.py", kind=GraphNodeKind.CORE, step_index=1),
                GraphNode(id="caller.py", label="caller.py", file_path="caller.py", kind=GraphNodeKind.CALLER, step_index=2),
            ],
            edges=[
                GraphEdge(source="caller.py", target="core.py", kind=GraphEdgeKind.CALLS, label="calls calc"),
            ],
            reading_order=["core.py", "caller.py"],
        ),
    )
    md = render_markdown(story)
    # N0 is core.py (S1), N1 is caller.py (S2): arrow must point N0 --> N1 (impact direction)
    assert 'N0 -->|"called via calc"| N1' in md
    assert "由 **DiffStory** 本地生成" in md


def test_markdown_escapes_summary_html_and_notes_risk_truncation() -> None:
    """Verify `<summary>` escapes raw HTML tags and >15 risks prints an omission notice."""
    story = _malicious_story()
    story.steps[0].title = "Fix <img src=x> & Generic<T>"
    story.risks = [
        RiskItem(
            id=f"R{i}",
            severity=RiskSeverity.MEDIUM,
            category=RiskCategory.UNTESTED_SYMBOL,
            title=f"Risk {i}",
            description="desc",
            file_path="a.py",
            line=i,
        )
        for i in range(1, 19)
    ]
    md = render_markdown(story)
    assert "<img src=x>" not in md
    assert "&lt;img src=x&gt;" in md
    assert "3 more risk alert(s)" in md


def test_rendered_html_inline_js_passes_node_syntax_check(tmp_path: object) -> None:
    """Run `node --check` on the rendered report's inline JS whenever Node.js is available."""
    import re
    import shutil
    import subprocess
    from pathlib import Path

    node_bin = shutil.which("node")
    if not node_bin:
        return
    assert isinstance(tmp_path, Path)
    html_out = render_html(_malicious_story())
    scripts = re.findall(r"<script>(.*?)</script>", html_out, re.S)
    assert scripts
    js_file = tmp_path / "report_inline.js"
    js_file.write_text(scripts[-1], encoding="utf-8")
    proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Inline JS syntax error: {proc.stderr}"
