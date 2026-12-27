"""GitHub PR comment Markdown renderer with strict Mermaid & table sanitization."""

from __future__ import annotations

import html
import re

from diffstory.models import GraphEdgeKind, GraphNodeKind, ReviewStory, RiskSeverity

_SEVERITY_ICON: dict[RiskSeverity, str] = {
    RiskSeverity.HIGH: "🔴",
    RiskSeverity.MEDIUM: "🟠",
    RiskSeverity.LOW: "🟡",
    RiskSeverity.INFO: "🔵",
}


def sanitize_mermaid_label(raw: str) -> str:
    """Sanitize any string so it is 100% safe inside a quoted Mermaid node or edge label."""
    cleaned = raw.replace("\r", " ").replace("\n", " ")
    cleaned = cleaned.replace('"', "'").replace("`", "'")
    cleaned = cleaned.replace("<", " ").replace(">", " ")
    cleaned = cleaned.replace("|", "/").replace(";", ",")
    cleaned = re.sub(r"[\[\]{}()]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > 64:
        cleaned = cleaned[:61] + "..."
    return cleaned or "node"


def _escape_md_cell(text: str, *, escape_html: bool = False) -> str:
    cleaned = text.replace("\n", " ").replace("|", r"\|").strip()
    if escape_html:
        cleaned = html.escape(cleaned, quote=False)
    return cleaned


def _mermaid_impact_label(edge_kind: GraphEdgeKind, raw_label: str, line: int | None = None) -> str:
    """Format an edge label in impact-propagation direction (dependency -> dependent)."""
    suffix = f" L{line}" if line else ""
    if edge_kind == GraphEdgeKind.IMPACTS:
        sym = raw_label.removeprefix("uses ").strip()
        return sanitize_mermaid_label(f"impacts via {sym}{suffix}" if sym else f"impacts{suffix}")
    if edge_kind == GraphEdgeKind.TESTS:
        sym = raw_label.removeprefix("tests ").strip()
        return sanitize_mermaid_label(f"tested by {sym}" if sym and sym != "tests" else "tested by")
    if edge_kind == GraphEdgeKind.CALLS:
        sym = raw_label.removeprefix("calls ").strip()
        return sanitize_mermaid_label(f"called via {sym}" if sym else "called by")
    if edge_kind == GraphEdgeKind.INHERITS:
        return sanitize_mermaid_label("extended by")
    return sanitize_mermaid_label("imported by")


def _render_mermaid(story: ReviewStory) -> str:
    nodes = story.graph.nodes[:40]
    if not nodes:
        return ""
    id_map = {node.id: f"N{idx}" for idx, node in enumerate(nodes)}
    lines: list[str] = ["```mermaid", "flowchart LR"]

    for node in nodes:
        mid = id_map[node.id]
        prefix = ""
        if node.risk_level == RiskSeverity.HIGH:
            prefix = "[HIGH] "
        elif node.risk_level == RiskSeverity.MEDIUM:
            prefix = "[WARN] "
        elif not node.is_in_diff:
            prefix = "[EXT] "
        elif node.kind == GraphNodeKind.TEST:
            prefix = "[TEST] "
        step_tag = f" S{node.step_index}" if node.step_index else ""
        label = sanitize_mermaid_label(f"{prefix}{node.label}{step_tag}")
        lines.append(f'    {mid}["{label}"]')

    edge_count = 0
    for edge in story.graph.edges:
        if edge.source not in id_map or edge.target not in id_map:
            continue
        # Unified with HTML SVG: flow left-to-right in impact direction (target core -> source caller/test/ext)
        dep_from = id_map[edge.target]
        dep_to = id_map[edge.source]
        lbl = _mermaid_impact_label(edge.kind, edge.label, edge.line)
        arrow = "-.->" if edge.kind in (GraphEdgeKind.TESTS, GraphEdgeKind.IMPACTS) else "-->"
        lines.append(f'    {dep_from} {arrow}|"{lbl}"| {dep_to}')
        edge_count += 1
        if edge_count >= 60:
            break

    # Styling classes for visual clarity on GitHub
    lines.append("    classDef high fill:#fee2e2,stroke:#dc2626,color:#7f1d1d")
    lines.append("    classDef med fill:#fef3c7,stroke:#d97706,color:#78350f")
    lines.append("    classDef test fill:#dcfce7,stroke:#16a34a,color:#14532d")
    lines.append("    classDef ext fill:#f3e8ff,stroke:#9333ea,stroke-dasharray: 5 5,color:#581c87")

    for node in nodes:
        mid = id_map[node.id]
        if node.risk_level == RiskSeverity.HIGH:
            lines.append(f"    class {mid} high")
        elif node.risk_level == RiskSeverity.MEDIUM:
            lines.append(f"    class {mid} med")
        elif not node.is_in_diff:
            lines.append(f"    class {mid} ext")
        elif node.kind == GraphNodeKind.TEST:
            lines.append(f"    class {mid} test")

    lines.append("```")
    return "\n".join(lines)


def render_markdown(story: ReviewStory) -> str:
    """Render a compact, GitHub-PR-ready Markdown review guide."""
    is_zh = story.lang == "zh"
    s = story.stats
    parts: list[str] = []

    title = (
        f"## DiffStory 审查导览：`{story.repo_name}` ({story.diff_spec})"
        if is_zh
        else f"## DiffStory Review Map: `{story.repo_name}` ({story.diff_spec})"
    )
    parts.append(title)
    parts.append("")
    parts.append(f"> **TL;DR**: {story.tldr}")
    parts.append("")

    # Compact metrics line
    if is_zh:
        parts.append(
            f"**变更概览**：{s.get('active_files', 0)} 个核心文件"
            f"（+{s.get('additions', 0)} / -{s.get('deletions', 0)}，"
            f"已折叠 {s.get('noise_files', 0)} 个噪音文件） · "
            f"{s.get('symbol_changes', 0)} 处符号改动 · "
            f"{s.get('breaking_changes', 0)} 处签名变更 · "
            f"{s.get('risks_total', 0)} 项风险提示"
        )
    else:
        parts.append(
            f"**Summary**: {s.get('active_files', 0)} active file(s) "
            f"(+{s.get('additions', 0)} / -{s.get('deletions', 0)}, "
            f"{s.get('noise_files', 0)} noise collapsed) · "
            f"{s.get('symbol_changes', 0)} symbol change(s) · "
            f"{s.get('breaking_changes', 0)} breaking change(s) · "
            f"{s.get('risks_total', 0)} risk alert(s)"
        )
    parts.append("")

    # Risk Radar
    if story.risks:
        parts.append("### 风险雷达" if is_zh else "### Risk Radar")
        parts.append("")
        for risk in story.risks[:15]:
            icon = _SEVERITY_ICON.get(risk.severity, "•")
            loc = f"`{risk.file_path}:{risk.line}`" if risk.line else f"`{risk.file_path}`"
            parts.append(f"- {icon} **[{risk.severity.value.upper()}] {risk.title}** ({loc}) — {risk.description}")
        if len(story.risks) > 15:
            omitted_r = len(story.risks) - 15
            parts.append(
                f"- *… 另有 {omitted_r} 项风险告警，请下载完整离线 HTML 报告查看。*"
                if is_zh
                else f"- *… and {omitted_r} more risk alert(s) — see the full offline HTML report.*"
            )
        parts.append("")

    # Mermaid Impact Graph
    mermaid_block = _render_mermaid(story)
    if mermaid_block:
        parts.append("### 变更影响图" if is_zh else "### Change Impact Graph")
        parts.append("")
        parts.append(mermaid_block)
        parts.append("")

    # Reading Order Table
    if story.steps:
        parts.append("### 推荐阅读顺序" if is_zh else "### Recommended Reading Order")
        parts.append("")
        if is_zh:
            parts.append("| 步骤 | 主题 | 核心文件 | 风险标记 |")
        else:
            parts.append("| Step | Focus | Key Files | Risk Flags |")
        parts.append("| :--- | :--- | :--- | :--- |")
        for step in story.steps:
            files_preview = ", ".join(f"`{_escape_md_cell(f)}`" for f in step.files[:4])
            if len(step.files) > 4:
                files_preview += f" (+{len(step.files) - 4})"
            risk_badge = ", ".join(step.risk_ids) if step.risk_ids else "—"
            parts.append(
                f"| {step.index} | **{_escape_md_cell(step.title, escape_html=True)}** | {files_preview} | {_escape_md_cell(risk_badge)} |"
            )
        parts.append("")

        # Collapsible step details
        for step in story.steps:
            safe_title = html.escape(step.title)
            parts.append("<details>")
            if is_zh:
                parts.append(
                    f"<summary><strong>步骤 {step.index}：{safe_title}</strong>（{len(step.files)} 个文件）</summary>"
                )
            else:
                parts.append(
                    f"<summary><strong>Step {step.index}: {safe_title}</strong> ({len(step.files)} file(s))</summary>"
                )
            parts.append("")
            parts.append(step.summary)
            if step.why:
                parts.append("")
                parts.append(f"- **{'阅读原因' if is_zh else 'Why review here'}**: {step.why}")
            if step.symbols:
                syms = ", ".join(f"`{sym}`" for sym in step.symbols[:10])
                parts.append(f"- **{'关键符号' if is_zh else 'Key symbols'}**: {syms}")
            if step.review_checkpoints:
                parts.append("")
                parts.append("**审查要点：**" if is_zh else "**Review Checkpoints:**")
                for cp in step.review_checkpoints:
                    parts.append(f"- [ ] {cp}")
            parts.append("")
            parts.append("</details>")
            parts.append("")

    if story.noise_files:
        parts.append("<details>")
        parts.append(
            f"<summary>{'已自动折叠的噪音文件' if is_zh else 'Collapsed low-signal / noise files'} ({len(story.noise_files)})</summary>"
        )
        parts.append("")
        for nf in story.noise_files:
            parts.append(f"- `{nf.path}` ({nf.noise_reason.value}, +{nf.additions}/-{nf.deletions})")
        parts.append("")
        parts.append("</details>")
        parts.append("")

    if is_zh:
        mode_label = (
            f"LLM 校验（{story.grounding.provider}/{story.grounding.model}，已拦截 {story.grounding.dropped_references} 处幻觉引用）"
            if story.grounding.mode == "llm"
            else "纯静态 AST（`--no-llm`）"
        )
        parts.append(f"---\n<sub>由 **DiffStory** 本地生成 · 模式：{mode_label}</sub>")
    else:
        mode_label = (
            f"LLM ({story.grounding.provider}/{story.grounding.model}, dropped {story.grounding.dropped_references} ungrounded refs)"
            if story.grounding.mode == "llm"
            else "Pure Static AST (`--no-llm`)"
        )
        parts.append(f"---\n<sub>Generated locally by **DiffStory** · Mode: {mode_label}</sub>")
    return "\n".join(parts) + "\n"
