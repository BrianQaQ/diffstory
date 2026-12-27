"""Additional edge-case, budget-truncation, and 50-file performance tests."""

from __future__ import annotations

import time
from collections.abc import Callable

from diffstory.models import RiskCategory
from diffstory.narrator.prompt import build_llm_messages
from diffstory.pipeline import run_pipeline
from tests.conftest import TempGitRepo


def test_50_file_pr_static_performance_under_3_seconds(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify non-functional requirement: 50-file PR completes in < 3s in `--no-llm` mode."""
    repo = make_git_repo("perf-50-files")
    repo.write("src/base.py", "def core_fn(x: int) -> int:\n    return x + 1\n")
    for i in range(49):
        repo.write(
            f"src/mod_{i:02d}.py",
            f"from src.base import core_fn\n\ndef worker_{i:02d}(v: int) -> int:\n    return core_fn(v + {i})\n",
        )
    repo.commit_all("initial 50 files")

    repo.checkout_new("feat/scale")
    repo.write("src/base.py", "def core_fn(x: int, scale: int) -> int:\n    return x * scale\n")
    for i in range(49):
        repo.write(
            f"src/mod_{i:02d}.py",
            f"from src.base import core_fn\n\ndef worker_{i:02d}(v: int) -> int:\n    return core_fn(v + {i}, 2)\n",
        )
    repo.commit_all("feat: add scale factor across 50 files")

    t0 = time.perf_counter()
    bundle, story = run_pipeline(repo.root, diff_spec="main..HEAD", no_llm=True)
    elapsed = time.perf_counter() - t0

    assert len(bundle.active_files) == 50
    assert elapsed < 3.0, f"50-file static analysis took {elapsed:.2f}s (budget < 3.0s)"
    assert story.stats["breaking_changes"] >= 1
    assert any(r.category == RiskCategory.HIGH_BLAST_RADIUS for r in story.risks)


def test_prompt_builder_respects_max_diff_chars_budget(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    repo = make_git_repo("budget-repo")
    repo.write("src/big.py", "def big() -> str:\n    return 'a'\n")
    repo.commit_all("init")
    repo.checkout_new("feat/big")
    repo.write("src/big.py", "def big() -> str:\n    return '" + ("x" * 20000) + "'\n")
    repo.commit_all("feat: huge string")

    bundle, story = run_pipeline(repo.root, diff_spec="main..HEAD", no_llm=True)
    messages = build_llm_messages(bundle, story, lang="zh", max_diff_chars=4500)
    assert len(messages) == 2
    assert "truncated for token budget" in messages[1]["content"]
    assert "简体中文" in messages[1]["content"]


def test_empty_diff_produces_clean_story(make_git_repo: Callable[[str], TempGitRepo]) -> None:
    repo = make_git_repo("empty-diff-repo")
    repo.write("src/a.py", "def ok() -> bool:\n    return True\n")
    repo.commit_all("init")

    bundle, story = run_pipeline(repo.root, diff_spec="HEAD..HEAD", no_llm=True, lang="zh")
    assert len(bundle.files) == 0
    assert story.steps == []
    assert "未检测到" in story.tldr


def test_large_patch_records_omitted_lines_metadata(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify >500-line file diffs populate `omitted_lines` without injecting raw English text."""
    repo = make_git_repo("large-patch-repo")
    repo.write("src/big_table.py", "DATA = []\n")
    repo.commit_all("init")

    repo.checkout_new("feat/many-lines")
    lines = ["DATA = ["] + [f"    {i}," for i in range(560)] + ["]"]
    repo.write("src/big_table.py", "\n".join(lines) + "\n")
    repo.commit_all("feat: add 560 entries")

    _, story = run_pipeline(repo.root, diff_spec="main..HEAD", no_llm=True, lang="zh")
    snippet = story.steps[0].snippets[0]
    assert snippet.omitted_lines > 0
    assert "more diff lines omitted" not in snippet.patch
