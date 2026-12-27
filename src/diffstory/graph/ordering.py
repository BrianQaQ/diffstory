"""Cycle-safe topological ordering and deterministic static walkthrough generation."""

from __future__ import annotations

import heapq
from collections import defaultdict
from pathlib import PurePosixPath

from diffstory.models import (
    ChangeType,
    DiffBundle,
    FileDiff,
    GraphNodeKind,
    GroundingStats,
    ImpactGraph,
    ReviewStep,
    ReviewStory,
    RiskItem,
    RiskSeverity,
    SymbolChange,
    WalkthroughSnippet,
)

_KIND_PRIORITY: dict[GraphNodeKind, int] = {
    GraphNodeKind.CORE: 1,
    GraphNodeKind.ENTRY: 2,
    GraphNodeKind.CALLER: 3,
    GraphNodeKind.TEST: 4,
    GraphNodeKind.CONFIG: 5,
    GraphNodeKind.NOISE: 6,
}

_MAX_PATCH_LINES = 500


def compute_reading_order(graph: ImpactGraph) -> list[str]:
    """Compute a deterministic, cycle-safe reading order for in-diff nodes.

    Dependencies (providers / core contracts) are ordered BEFORE their dependents (callers / tests),
    so reviewers understand data structures and core logic before reading call sites.
    """
    in_diff_nodes = {n.id: n for n in graph.nodes if n.is_in_diff}
    if not in_diff_nodes:
        return []

    # Edge `source -> target` means `source` depends on `target`, so read `target` BEFORE `source`.
    prereqs: dict[str, set[str]] = {nid: set() for nid in in_diff_nodes}
    dependents: dict[str, list[str]] = defaultdict(list)

    for edge in graph.edges:
        if (
            edge.source in in_diff_nodes
            and edge.target in in_diff_nodes
            and edge.source != edge.target
            and edge.target not in prereqs[edge.source]
        ):
            prereqs[edge.source].add(edge.target)
            dependents[edge.target].append(edge.source)

    in_degree: dict[str, int] = {nid: len(ps) for nid, ps in prereqs.items()}

    def node_sort_key(nid: str) -> tuple[int, int, str]:
        node = in_diff_nodes[nid]
        has_breaking = 0 if any(c.is_breaking for c in node.symbol_changes) else 1
        return (_KIND_PRIORITY.get(node.kind, 9), has_breaking, nid)

    heap: list[tuple[int, int, str]] = [node_sort_key(nid) for nid, deg in in_degree.items() if deg == 0]
    heapq.heapify(heap)

    ordered: list[str] = []
    visited: set[str] = set()

    while len(ordered) < len(in_diff_nodes):
        if not heap:
            # Break cycle deterministically: choose remaining node with smallest in-degree and highest priority
            remaining = [nid for nid in in_diff_nodes if nid not in visited]
            chosen = min(remaining, key=lambda nid: (in_degree[nid], *node_sort_key(nid)))
            heapq.heappush(heap, node_sort_key(chosen))

        _, _, current = heapq.heappop(heap)
        if current in visited:
            continue
        visited.add(current)
        ordered.append(current)

        for dep in dependents.get(current, ()):
            if dep in visited:
                continue
            in_degree[dep] = max(0, in_degree[dep] - 1)
            if in_degree[dep] == 0:
                heapq.heappush(heap, node_sort_key(dep))

    graph.reading_order = ordered
    return ordered


def _trim_patch(fdiff: FileDiff) -> tuple[int, int, str, int]:
    if not fdiff.hunks:
        return 1, 1, fdiff.patch_text[:2000], 0
    if fdiff.change_type == ChangeType.DELETED or (
        fdiff.hunks[0].new_start == 0 and fdiff.hunks[-1].new_count == 0
    ):
        start_line = fdiff.hunks[0].old_start or 1
        end_line = fdiff.hunks[-1].old_end or start_line
    else:
        start_line = fdiff.hunks[0].new_start or fdiff.hunks[0].old_start or 1
        end_line = fdiff.hunks[-1].new_end or fdiff.hunks[-1].old_end or start_line
    lines = fdiff.patch_text.splitlines()
    # Skip redundant `diff --git` / `index` preamble for crisp snippet display
    body_start = 0
    for idx, line in enumerate(lines):
        if line.startswith("@@ "):
            body_start = idx
            break
    snippet_lines = lines[body_start:]
    omitted = 0
    if len(snippet_lines) > _MAX_PATCH_LINES:
        omitted = len(snippet_lines) - _MAX_PATCH_LINES
        snippet_lines = snippet_lines[:_MAX_PATCH_LINES]
    return start_line, max(start_line, end_line), "\n".join(snippet_lines), omitted


def _step_labels(lang: str) -> dict[str, tuple[str, str]]:
    if lang == "zh":
        return {
            "breaking": ("核心契约与破坏性签名变更", "优先核对公开接口/签名改动及其上下游兼容性"),
            "core": ("核心逻辑与模块实现", "沿着依赖顺序理解本次改动的业务主干"),
            "caller": ("调用方适配与入口联动", "确认上游入口和调用点是否与核心改动保持一致"),
            "test": ("单元测试与行为验证", "核对新增/修改的测试是否覆盖关键边界与异常路径"),
            "config": ("配置、构建与文档更新", "检查依赖版本、配置项与说明文档是否同步"),
        }
    return {
        "breaking": ("Core Contracts & Breaking API Changes", "Review public signature or contract changes first to understand downstream impact"),
        "core": ("Core Implementation & Logic", "Follow the dependency-ordered core modules implementing the main behavior"),
        "caller": ("Entry Points & Caller Updates", "Verify call sites and entry points align with the core module changes"),
        "test": ("Unit Tests & Verification", "Confirm tests cover the new behavior and important edge cases"),
        "config": ("Configuration, Build & Docs", "Check manifests, config files, and documentation updates"),
    }


def _build_checkpoints(
    category: str,
    step_files: list[str],
    step_risks: list[RiskItem],
    symbol_changes: dict[str, list[SymbolChange]],
    lang: str,
) -> list[str]:
    checkpoints: list[str] = []
    for r in step_risks[:3]:
        checkpoints.append(f"[{r.severity.value.upper()}] {r.title}")

    if not checkpoints:
        if category == "test":
            checkpoints.append(
                "确认测试覆盖了正常路径与边界异常场景" if lang == "zh" else "Verify tests exercise both happy paths and failure edge cases"
            )
        elif category == "config":
            checkpoints.append(
                "确认配置默认值向后兼容，无敏感信息硬编码" if lang == "zh" else "Check default config values are backward-compatible with no secrets"
            )
        else:
            sym_count = sum(len(symbol_changes.get(p, [])) for p in step_files)
            if lang == "zh":
                checkpoints.append(f"核对本组 {len(step_files)} 个文件（{sym_count} 处符号改动）的边界与错误处理")
            else:
                checkpoints.append(
                    f"Review boundary handling and error paths across {len(step_files)} file(s) ({sym_count} symbol change(s))"
                )
    return checkpoints


def _module_group_key(file_path: str) -> str:
    """Derive a human-readable module/directory bucket for splitting large PRs."""
    parts = PurePosixPath(file_path.replace("\\", "/")).parts
    if len(parts) >= 3:
        return "/".join(parts[:2])
    if len(parts) == 2:
        return parts[0]
    return "root"


def _split_bucket_by_module(
    bucket_files: list[str],
    *,
    lang: str = "en",
    max_per_step: int = 6,
    max_chunk_size: int = 8,
) -> list[tuple[str | None, list[str]]]:
    """Split large non-breaking buckets by module directory and chunk oversized flat directories."""
    if len(bucket_files) <= max_per_step:
        return [(None, bucket_files)]

    grouped: dict[str, list[str]] = {}
    for path in bucket_files:
        key = _module_group_key(path)
        grouped.setdefault(key, []).append(path)

    initial_groups: list[tuple[str | None, list[str]]] = (
        [(None, bucket_files)] if len(grouped) <= 1 else list(grouped.items())
    )

    result: list[tuple[str | None, list[str]]] = []
    for mod_name, files in initial_groups:
        if len(files) <= max_chunk_size:
            result.append((mod_name, files))
            continue
        total_chunks = (len(files) + max_chunk_size - 1) // max_chunk_size
        for c_idx in range(total_chunks):
            chunk = files[c_idx * max_chunk_size : (c_idx + 1) * max_chunk_size]
            part_lbl = (
                f"第 {c_idx + 1}/{total_chunks} 批"
                if lang == "zh"
                else f"Part {c_idx + 1}/{total_chunks}"
            )
            label = f"{mod_name} · {part_lbl}" if mod_name else part_lbl
            result.append((label, chunk))
    return result


def build_static_story(
    bundle: DiffBundle,
    graph: ImpactGraph,
    symbol_changes: dict[str, list[SymbolChange]],
    risks: list[RiskItem],
    *,
    lang: str = "en",
    elapsed_seconds: float = 0.0,
    ast_backends: list[str] | None = None,
) -> ReviewStory:
    """Assemble a complete, deterministic `ReviewStory` using static AST + Graph analysis only."""
    ordered_ids = compute_reading_order(graph)
    files_by_path = {f.path: f for f in bundle.files}
    nodes_by_id = {n.id: n for n in graph.nodes}
    risks_by_file: dict[str, list[RiskItem]] = defaultdict(list)
    for r in risks:
        risks_by_file[r.file_path].append(r)

    buckets: dict[str, list[str]] = {
        "breaking": [],
        "core": [],
        "caller": [],
        "test": [],
        "config": [],
    }

    for nid in ordered_ids:
        node = nodes_by_id[nid]
        has_breaking = any(c.is_breaking for c in node.symbol_changes)
        if has_breaking and node.kind not in (GraphNodeKind.TEST, GraphNodeKind.CONFIG):
            buckets["breaking"].append(nid)
        elif node.kind == GraphNodeKind.TEST:
            buckets["test"].append(nid)
        elif node.kind == GraphNodeKind.CONFIG:
            buckets["config"].append(nid)
        elif node.kind in (GraphNodeKind.CALLER, GraphNodeKind.ENTRY):
            buckets["caller"].append(nid)
        else:
            buckets["core"].append(nid)

    labels = _step_labels(lang)
    steps: list[ReviewStep] = []
    step_idx = 0

    for category in ("breaking", "core", "caller", "test", "config"):
        bucket_files = buckets[category]
        if not bucket_files:
            continue
        base_title, why = labels[category]
        sub_groups = (
            [(None, bucket_files)]
            if category == "breaking"
            else _split_bucket_by_module(bucket_files, lang=lang)
        )

        for mod_name, group_files in sub_groups:
            step_idx += 1
            title = f"{base_title} — {mod_name}" if mod_name else base_title

            step_symbols: list[str] = []
            step_risks: list[RiskItem] = []
            snippets: list[WalkthroughSnippet] = []

            for path in group_files:
                node = nodes_by_id[path]
                node.step_index = step_idx
                changes = symbol_changes.get(path, [])
                step_symbols.extend(c.qualified_name for c in changes[:5])
                step_risks.extend(risks_by_file.get(path, []))

                fdiff = files_by_path.get(path)
                if fdiff is not None:
                    start_l, end_l, patch, omitted = _trim_patch(fdiff)
                    primary_sym = changes[0].qualified_name if changes else None
                    snippets.append(
                        WalkthroughSnippet(
                            file_path=path,
                            change_type=fdiff.change_type,
                            old_path=fdiff.old_path,
                            start_line=start_l,
                            end_line=end_l,
                            symbol_name=primary_sym,
                            patch=patch,
                            omitted_lines=omitted,
                        )
                    )

            add_sum = sum(files_by_path[p].additions for p in group_files if p in files_by_path)
            del_sum = sum(files_by_path[p].deletions for p in group_files if p in files_by_path)
            step_sym_total = sum(len(symbol_changes.get(p, [])) for p in group_files)
            if lang == "zh":
                summary = f"涉及 {len(group_files)} 个文件（+{add_sum}/-{del_sum}），共定位 {step_sym_total} 处符号改动。"
            else:
                summary = (
                    f"Covers {len(group_files)} file(s) (+{add_sum}/-{del_sum}) "
                    f"with {step_sym_total} AST-verified symbol change(s)."
                )

            steps.append(
                ReviewStep(
                    index=step_idx,
                    title=title,
                    summary=summary,
                    why=why,
                    category=category,
                    files=group_files,
                    symbols=list(dict.fromkeys(step_symbols)),
                    review_checkpoints=_build_checkpoints(category, group_files, step_risks, symbol_changes, lang),
                    risk_ids=[r.id for r in step_risks],
                    snippets=snippets,
                )
            )

    total_symbols = sum(len(v) for v in symbol_changes.values())
    breaking_count = sum(1 for v in symbol_changes.values() for c in v if c.is_breaking)
    high_risks = sum(1 for r in risks if r.severity == RiskSeverity.HIGH)

    if not bundle.active_files:
        tldr = (
            "未检测到实质性源码改动（或全部为可忽略噪音文件）。"
            if lang == "zh"
            else "No substantive source code changes detected (only empty or collapsed noise files)."
        )
    elif lang == "zh":
        tldr = (
            f"本次 `{bundle.diff_spec}` 共修改 {len(bundle.active_files)} 个核心文件"
            f"（+{bundle.active_additions}/-{bundle.active_deletions}，折叠 {len(bundle.noise_files)} 个噪音文件），"
            f"检测到 {total_symbols} 处符号改动、{breaking_count} 处破坏性签名变更与 {len(risks)} 项风险提示，"
            f"已按依赖拓扑拆解为 {len(steps)} 个阅读步骤。"
        )
    else:
        tldr = (
            f"Changes in `{bundle.diff_spec}` touch {len(bundle.active_files)} active file(s) "
            f"(+{bundle.active_additions}/-{bundle.active_deletions}, {len(bundle.noise_files)} noise collapsed), "
            f"with {total_symbols} symbol change(s), {breaking_count} breaking API change(s), and {len(risks)} risk finding(s) "
            f"organized into {len(steps)} dependency-ordered review step(s)."
        )

    return ReviewStory(
        repo_name=bundle.repo_name,
        repo_root=bundle.repo_root,
        diff_spec=bundle.diff_spec,
        lang=lang,
        tldr=tldr,
        stats={
            "total_files": len(bundle.files),
            "active_files": len(bundle.active_files),
            "noise_files": len(bundle.noise_files),
            "additions": bundle.active_additions,
            "deletions": bundle.active_deletions,
            "total_additions": bundle.total_additions,
            "total_deletions": bundle.total_deletions,
            "symbol_changes": total_symbols,
            "breaking_changes": breaking_count,
            "risks_total": len(risks),
            "risks_high": high_risks,
            "steps": len(steps),
            "graph_nodes": len(graph.nodes),
            "graph_edges": len(graph.edges),
        },
        graph=graph,
        risks=risks,
        steps=steps,
        noise_files=bundle.noise_files,
        grounding=GroundingStats(
            mode="static",
            ast_backends=ast_backends or [],
            valid_references=len(ordered_ids),
            dropped_references=0,
            fallback_used=False,
            elapsed_seconds=round(elapsed_seconds, 3),
        ),
    )
