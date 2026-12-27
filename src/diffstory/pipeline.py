"""High-level orchestration pipeline connecting all 5 DiffStory stages."""

from __future__ import annotations

import time
from pathlib import Path

import httpx

from diffstory.ast.registry import analyze_diff_bundle
from diffstory.config import DiffStoryConfig, load_config
from diffstory.git.runner import GitRunner
from diffstory.graph.builder import build_impact_graph
from diffstory.graph.ordering import build_static_story
from diffstory.graph.risk import analyze_risks
from diffstory.models import DiffBundle, ReviewStory
from diffstory.narrator.validator import enhance_story_with_llm


def run_pipeline(
    repo_path: str | Path = ".",
    *,
    diff_spec: str | None = None,
    commit: str | None = None,
    staged: bool = False,
    unstaged: bool = False,
    pr_number: int | None = None,
    config: DiffStoryConfig | None = None,
    lang: str | None = None,
    no_llm: bool | None = None,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    http_client: httpx.Client | None = None,
) -> tuple[DiffBundle, ReviewStory]:
    """Execute the full 5-stage DiffStory analysis pipeline and return `(bundle, story)`."""
    t0 = time.perf_counter()
    git_runner = GitRunner(repo_path)
    cfg = config or load_config(
        git_runner.repo_root,
        lang=lang,
        no_llm=no_llm,
        provider=provider,
        model=model,
        base_url=base_url,
    )

    bundle = git_runner.collect_diff(
        diff_spec=diff_spec,
        commit=commit,
        staged=staged,
        unstaged=unstaged,
        pr_number=pr_number,
        preferred_base=cfg.base_branch,
        ignore_patterns=cfg.ignore_patterns,
    )

    analyses, symbol_changes = analyze_diff_bundle(bundle, git_runner=git_runner)
    graph = build_impact_graph(bundle, analyses, symbol_changes, git_runner=git_runner)
    risks = analyze_risks(bundle, graph, symbol_changes, rules=cfg.risk_rules, lang=cfg.lang)

    ast_backends = sorted({a.backend for a in analyses.values() if a.backend and a.backend != "none"})
    static_elapsed = time.perf_counter() - t0
    story = build_static_story(
        bundle,
        graph,
        symbol_changes,
        risks,
        lang=cfg.lang,
        elapsed_seconds=static_elapsed,
        ast_backends=ast_backends,
    )

    if cfg.llm.enabled and cfg.llm.provider != "none" and bundle.active_files:
        story = enhance_story_with_llm(
            bundle,
            story,
            symbol_changes,
            cfg.llm,
            http_client=http_client,
        )

    return bundle, story
