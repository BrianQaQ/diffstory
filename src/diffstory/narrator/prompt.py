"""Token-budgeted prompt construction grounded strictly in static AST & graph facts."""

from __future__ import annotations

import json
from typing import Any

from diffstory.models import DiffBundle, ReviewStory, RiskSeverity

_SYSTEM_PROMPT = """You are DiffStory, an expert principal engineer creating a clear, concise code-review walkthrough for a Pull Request or Git diff.

STRICT GROUNDING RULES:
1. You MUST ONLY cite file paths that appear verbatim in `allowed_files`.
2. You MUST ONLY cite symbol names that appear verbatim in `allowed_symbols` (or omit symbols if none apply).
3. Organize all changed files into 1 to 6 logical comprehension steps (use 1 step for tiny 1-2 file diffs; up to 6 steps for larger diffs, e.g., contracts/models -> core logic -> callers -> tests -> config).
4. Return ONLY valid JSON matching the exact schema below—no prose outside the JSON object.

OUTPUT JSON SCHEMA:
{
  "tldr": "One crisp sentence summarizing intent and main risk.",
  "steps": [
    {
      "title": "Short imperative step title",
      "summary": "1-2 sentence explanation of what changed in this group",
      "why": "Why these files should be reviewed together at this point",
      "category": "breaking | core | caller | test | config",
      "files": ["exact/path/from/allowed_files.py"],
      "symbols": ["ExactSymbolName"],
      "review_checkpoints": ["Specific concrete check for the reviewer"]
    }
  ]
}
"""


def build_llm_messages(
    bundle: DiffBundle,
    static_story: ReviewStory,
    *,
    lang: str = "en",
    max_diff_chars: int = 60000,
) -> list[dict[str, str]]:
    """Build `[system, user]` chat messages strictly within `max_diff_chars`."""
    allowed_files = [f.path for f in bundle.active_files]
    allowed_symbols: list[str] = []
    for node in static_story.graph.nodes:
        for ch in node.symbol_changes:
            allowed_symbols.append(ch.qualified_name)
            allowed_symbols.append(ch.name)
    allowed_symbols = list(dict.fromkeys(allowed_symbols))

    # Prioritize files with higher risks so budget truncation drops low-risk patches first
    risk_rank: dict[str, int] = {}
    sev_score = {RiskSeverity.HIGH: 3, RiskSeverity.MEDIUM: 2, RiskSeverity.LOW: 1, RiskSeverity.INFO: 0}
    for r in static_story.risks:
        risk_rank[r.file_path] = max(risk_rank.get(r.file_path, 0), sev_score[r.severity])

    ordered_files = sorted(
        bundle.active_files,
        key=lambda f: (-risk_rank.get(f.path, 0), f.is_test, -(f.additions + f.deletions)),
    )

    budget = max(4000, max_diff_chars)
    used_chars = 0
    diff_excerpts: list[dict[str, Any]] = []
    for fdiff in ordered_files:
        patch = fdiff.patch_text
        remaining = budget - used_chars
        if remaining <= 200:
            break
        if len(patch) > remaining:
            patch = patch[:remaining] + "\n... (truncated for token budget)"
        used_chars += len(patch)
        excerpt: dict[str, Any] = {
            "path": fdiff.path,
            "change_type": fdiff.change_type.value,
            "additions": fdiff.additions,
            "deletions": fdiff.deletions,
            "is_test": fdiff.is_test,
            "patch": patch,
        }
        if fdiff.old_path:
            excerpt["old_path"] = fdiff.old_path
        diff_excerpts.append(excerpt)

    node_in_diff = {n.id: n.is_in_diff for n in static_story.graph.nodes}

    payload: dict[str, Any] = {
        "target_language": "Simplified Chinese (简体中文)" if lang == "zh" else "English",
        "repo_name": bundle.repo_name,
        "diff_spec": bundle.diff_spec,
        "commits": bundle.commits[:20],
        "allowed_files": allowed_files,
        "allowed_symbols": allowed_symbols[:100],
        "reading_order_hint": static_story.graph.reading_order,
        "impact_edges": [
            {
                "source": e.source,
                "target": e.target,
                "kind": e.kind.value,
                "label": e.label,
                **({"line": e.line} if e.line is not None else {}),
                **({"source_is_external": True} if not node_in_diff.get(e.source, True) else {}),
            }
            for e in static_story.graph.edges[:60]
        ],
        "risks": [
            {
                "id": r.id,
                "severity": r.severity.value,
                "category": r.category.value,
                "title": r.title,
                "file_path": r.file_path,
                "symbol_name": r.symbol_name,
            }
            for r in static_story.risks[:30]
        ],
        "diff_excerpts": diff_excerpts,
    }

    user_content = (
        f"Generate the review story JSON in {payload['target_language']} "
        f"strictly grounded on the verified data below:\n\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]
