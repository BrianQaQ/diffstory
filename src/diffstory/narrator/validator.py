"""Anti-hallucination Grounding Validator for LLM-generated review narratives."""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict

import httpx
from pydantic import BaseModel, Field, ValidationError

from diffstory.config import LlmConfig
from diffstory.graph.ordering import _trim_patch
from diffstory.models import (
    DiffBundle,
    GroundingStats,
    ReviewStep,
    ReviewStory,
    RiskItem,
    SymbolChange,
    WalkthroughSnippet,
)
from diffstory.narrator.prompt import build_llm_messages
from diffstory.narrator.provider import LlmClient, LlmProviderError

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)
_VALID_CATEGORIES = frozenset({"breaking", "core", "caller", "test", "config"})


class _LlmStepDraft(BaseModel):
    title: str
    summary: str
    why: str = ""
    category: str = "core"
    files: list[str] = Field(default_factory=list)
    symbols: list[str] = Field(default_factory=list)
    review_checkpoints: list[str] = Field(default_factory=list)


class _LlmNarrativeResponse(BaseModel):
    tldr: str
    steps: list[_LlmStepDraft] = Field(default_factory=list)


def _extract_json_object(raw_text: str) -> str:
    text = raw_text.strip()
    fence = _JSON_FENCE_RE.search(text)
    if fence:
        return fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text


def validate_and_apply_narrative(
    raw_llm_output: str,
    bundle: DiffBundle,
    static_story: ReviewStory,
    symbol_changes: dict[str, list[SymbolChange]],
    *,
    provider: str,
    model: str,
    elapsed_seconds: float,
) -> ReviewStory:
    """Validate LLM JSON strictly against AST/Git ground truth and merge onto `static_story`.

    Any hallucinated file paths or symbol names are stripped and tallied in `grounding.dropped_references`.
    If the output cannot be parsed or yields zero grounded steps, gracefully returns `static_story`
    with `fallback_used=True`.
    """
    try:
        extracted = _extract_json_object(raw_llm_output)
        parsed = _LlmNarrativeResponse.model_validate(json.loads(extracted))
    except (json.JSONDecodeError, ValidationError, TypeError) as exc:
        return _mark_fallback(
            static_story,
            provider=provider,
            model=model,
            reason=f"Invalid LLM JSON output: {exc}",
            elapsed_seconds=elapsed_seconds,
        )

    files_by_path = {f.path: f for f in bundle.active_files}
    valid_file_set = set(files_by_path.keys())
    valid_symbols: set[str] = set()
    for ch_list in symbol_changes.values():
        for ch in ch_list:
            valid_symbols.add(ch.qualified_name)
            valid_symbols.add(ch.name)

    risks_by_file: dict[str, list[RiskItem]] = defaultdict(list)
    for r in static_story.risks:
        risks_by_file[r.file_path].append(r)

    valid_refs = 0
    dropped_refs = 0
    covered_files: set[str] = set()
    grounded_steps: list[ReviewStep] = []

    for draft in parsed.steps:
        step_files: list[str] = []
        for fpath in draft.files:
            cleaned = fpath.strip()
            while cleaned.startswith("./"):
                cleaned = cleaned[2:]
            if cleaned in valid_file_set:
                # Deduplicate across steps so the same file never renders twice in HTML/Markdown
                if cleaned not in covered_files:
                    step_files.append(cleaned)
                    valid_refs += 1
                    covered_files.add(cleaned)
            else:
                dropped_refs += 1

        if not step_files:
            continue

        step_symbols: list[str] = []
        for sym in draft.symbols:
            sym_clean = sym.strip()
            if sym_clean in valid_symbols:
                if sym_clean not in step_symbols:
                    step_symbols.append(sym_clean)
                    valid_refs += 1
            else:
                dropped_refs += 1

        category = draft.category.strip().lower()
        if category not in _VALID_CATEGORIES:
            category = "core"

        step_risk_ids: list[str] = []
        snippets: list[WalkthroughSnippet] = []
        for path in step_files:
            for r in risks_by_file.get(path, []):
                if r.id not in step_risk_ids:
                    step_risk_ids.append(r.id)
            fdiff = files_by_path[path]
            start_l, end_l, patch, omitted = _trim_patch(fdiff)
            changes = symbol_changes.get(path, [])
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

        grounded_steps.append(
            ReviewStep(
                index=len(grounded_steps) + 1,
                title=draft.title.strip() or f"Step {len(grounded_steps) + 1}",
                summary=draft.summary.strip(),
                why=draft.why.strip(),
                category=category,
                files=step_files,
                symbols=step_symbols,
                review_checkpoints=[c.strip() for c in draft.review_checkpoints if c.strip()],
                risk_ids=step_risk_ids,
                snippets=snippets,
            )
        )

    if not grounded_steps:
        return _mark_fallback(
            static_story,
            provider=provider,
            model=model,
            reason="LLM produced zero grounded steps referencing real diff files",
            elapsed_seconds=elapsed_seconds,
            dropped_references=dropped_refs,
        )

    # Guarantee 100% file coverage: append any active files omitted by the LLM
    missing_files = [p for p in static_story.graph.reading_order if p not in covered_files]
    if missing_files:
        snippets = []
        risk_ids: list[str] = []
        missing_syms: list[str] = []
        for path in missing_files:
            fdiff = files_by_path[path]
            start_l, end_l, patch, omitted = _trim_patch(fdiff)
            changes = symbol_changes.get(path, [])
            missing_syms.extend(c.qualified_name for c in changes[:4])
            for r in risks_by_file.get(path, []):
                if r.id not in risk_ids:
                    risk_ids.append(r.id)
            snippets.append(
                WalkthroughSnippet(
                    file_path=path,
                    change_type=fdiff.change_type,
                    old_path=fdiff.old_path,
                    start_line=start_l,
                    end_line=end_l,
                    symbol_name=changes[0].qualified_name if changes else None,
                    patch=patch,
                    omitted_lines=omitted,
                )
            )
        is_zh = static_story.lang == "zh"
        grounded_steps.append(
            ReviewStep(
                index=len(grounded_steps) + 1,
                title="其余变更文件（自动补齐）" if is_zh else "Additional Changed Files (Auto-Included)",
                summary=(
                    f"自动补齐未被 LLM 提及的 {len(missing_files)} 个真实改动文件，确保 100% 覆盖。"
                    if is_zh
                    else f"Automatically included {len(missing_files)} modified file(s) omitted by the LLM to guarantee 100% diff coverage."
                ),
                why="保证任何真实变更都不会在导览中被遗漏。" if is_zh else "Ensures zero silent omissions during review.",
                category="core",
                files=missing_files,
                symbols=list(dict.fromkeys(missing_syms)),
                review_checkpoints=[],
                risk_ids=risk_ids,
                snippets=snippets,
            )
        )

    # Update graph node step indices to reflect the grounded LLM walkthrough
    updated_story = static_story.model_copy(deep=True)
    nodes_by_id = {n.id: n for n in updated_story.graph.nodes}
    for step in grounded_steps:
        for path in step.files:
            if path in nodes_by_id:
                nodes_by_id[path].step_index = step.index

    updated_story.tldr = parsed.tldr.strip() or static_story.tldr
    updated_story.steps = grounded_steps
    updated_story.stats["steps"] = len(grounded_steps)
    updated_story.grounding = GroundingStats(
        mode="llm",
        provider=provider,
        model=model,
        ast_backends=list(static_story.grounding.ast_backends),
        valid_references=valid_refs,
        dropped_references=dropped_refs,
        fallback_used=False,
        fallback_reason=None,
        elapsed_seconds=round(elapsed_seconds, 3),
    )
    return updated_story


def _mark_fallback(
    static_story: ReviewStory,
    *,
    provider: str,
    model: str,
    reason: str,
    elapsed_seconds: float,
    dropped_references: int = 0,
) -> ReviewStory:
    copy = static_story.model_copy(deep=True)
    copy.grounding = GroundingStats(
        mode="static",
        provider=provider,
        model=model,
        ast_backends=list(static_story.grounding.ast_backends),
        valid_references=len(copy.graph.reading_order),
        dropped_references=dropped_references,
        fallback_used=True,
        fallback_reason=reason,
        elapsed_seconds=round(elapsed_seconds, 3),
    )
    return copy


def enhance_story_with_llm(
    bundle: DiffBundle,
    static_story: ReviewStory,
    symbol_changes: dict[str, list[SymbolChange]],
    llm_config: LlmConfig,
    *,
    http_client: httpx.Client | None = None,
) -> ReviewStory:
    """Optionally enrich `static_story` via LLM, falling back cleanly on any failure."""
    if not llm_config.enabled or llm_config.provider == "none" or not bundle.active_files:
        return static_story

    t0 = time.perf_counter()
    messages = build_llm_messages(
        bundle,
        static_story,
        lang=static_story.lang,
        max_diff_chars=llm_config.max_diff_chars,
    )
    client = LlmClient(llm_config, http_client=http_client)
    try:
        raw_output = client.complete(messages)
    except LlmProviderError as exc:
        return _mark_fallback(
            static_story,
            provider=llm_config.provider,
            model=llm_config.model,
            reason=str(exc),
            elapsed_seconds=time.perf_counter() - t0,
        )

    return validate_and_apply_narrative(
        raw_output,
        bundle,
        static_story,
        symbol_changes,
        provider=llm_config.provider,
        model=llm_config.model,
        elapsed_seconds=time.perf_counter() - t0,
    )
