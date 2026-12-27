<h4 align="right"><strong>English</strong> | <a href="./README_zh.md">简体中文</a></h4>

# DiffStory

[![CI](https://github.com/BrianQaQ/diffstory/actions/workflows/ci.yml/badge.svg)](https://github.com/BrianQaQ/diffstory/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-Apache%202.0-green.svg)](./LICENSE)
[![Offline First](https://img.shields.io/badge/offline-100%25%20local%20AST-18181b.svg)](#why-diffstory)

**Stop reading 30-file AI PRs alphabetically.**  
DiffStory turns any Git diff or Pull Request into a **zero-hallucination interactive impact map + step-by-step review story**, backed by deterministic AST static analysis and optional grounded LLM narration.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/preview-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="./docs/preview-light.png" />
    <img alt="DiffStory interactive review workbench showing AST impact graph, breaking API signature diff, untouched external callers, and Risk Radar" src="./docs/preview-dark.png" width="100%" />
  </picture>
</p>

---

## Why DiffStory?

AI coding agents easily generate 20–50 file Pull Requests in minutes—yet GitHub still shows files flat in alphabetical order. DiffStory bridges the review gap with three core principles:

1. **AST-First, Zero Hallucinations**: Every node, dependency edge, breaking API signature / decorator / schema-field change, exact line number, and untouched caller is computed deterministically via Git + AST (`python ast` / structural parsers / optional `tree-sitter`). When an LLM is enabled, a strict **Grounding Validator** strips hallucinated paths/symbols, deduplicates across steps, and guarantees 100% file coverage.
2. **Privacy-First & 100% Offline by Default**: Zero API keys required, zero cloud uploads by default (even if `OPENAI_API_KEY` is in your shell environment—LLM mode is strictly opt-in via `--llm` / `--provider`), `< 1s` typical runtime via `git cat-file --batch` + `git grep`.
3. **Zero-CLI Local GUI (`diffstory ui`) + Offline Single-File HTML + PR Markdown**:
   - **Interactive Local GUI Workbench (`diffstory ui` / `diffstory-ui`)**: Clean 3-tier menu hierarchy (single unified topbar, collapsible outline + overview card, contextual step navigator & dropdown menus) with visual repository folder browser, branch/commit/staged/unstaged/PR switcher, one-click Re-analyze, visual Settings & Engine modal (with LLM connection test & `.diffstory.yml` save), Review Verdict builder (`Approve / Comment / Request Changes`), and one-click GitHub PR comment posting.
   - **Self-contained Offline HTML** (`diffstory-report.html`): Download straight from the GUI or CLI—zero external CDNs, orthogonal SVG impact graph (SVG/2x PNG export), Unified/Split LCS word-level diff, `High-Risk Only` linked filter, one-click **Open in IDE** (VS Code / Cursor / IntelliJ IDEA / Zed at exact line), `⌘K` Command Palette, `Shift+F` in-diff search, Scroll-Spy, inline Review Notes, and PR-fingerprinted `localStorage` progress.
   - **GitHub PR Comment Markdown** (`--format markdown` / `--also-markdown`): Unified-direction Mermaid impact diagram, Risk Radar with exact call-site line numbers, reading-order table, and collapsible checkpoints ready for `gh pr comment` or GitHub Actions.

---

## Architecture

```mermaid
flowchart LR
    A["1. Git Diff Source"] --> B["2. Multi-Language AST Engine"]
    B --> C["3. Impact Graph & Risk Radar"]
    C --> D["4. Topological / Grounded LLM Narrator"]
    D --> E["5. Offline HTML & PR Markdown Renderers"]
```

Supported languages out of the box: **Python, Java, TypeScript, JavaScript, C++, Go**.

---

## Quick Start

```bash
# Install locally (zero native build dependencies)
pip install -e .
# Optional: enable native tree-sitter grammars
pip install -e ".[treesitter]"
```

Run in any Git repository:

```bash
# 0. Launch the Zero-CLI Interactive Local GUI Workbench (switch repos, branches, PRs & settings visually)
diffstory ui

# 1. Pure offline static AST mode (default, zero API key, opens standalone interactive HTML)
diffstory --open

# 2. Inspect the latest commit or a specific commit/range
diffstory --commit HEAD --lang en
diffstory main..HEAD --lang zh

# 3. Pre-PR self-check on staged changes
diffstory --staged

# 4. Single-pass HTML + GitHub PR Markdown + CI risk gate
diffstory main..HEAD --format html -o diffstory-report.html \
  --also-markdown pr-review.md --fail-on high

# 5. Explicitly opt into grounded AI narrative (OpenAI-compatible, Anthropic, or local Ollama)
export OPENAI_API_KEY="sk-..."
diffstory --llm --provider openai --model gpt-4o-mini --lang en

# Local Ollama (100% private)
diffstory --llm --provider ollama --model qwen2.5-coder:14b --lang zh
```

---

## GitHub Action (Sticky PR Comment + HTML Artifact + CI Risk Gate)

Drop this into `.github/workflows/diffstory.yml` to automatically post and update a single sticky PR review map (single-pass execution, shallow-clone safe, 65KB comment-limit safe) and optionally fail CI on `high` risks:

```yaml
name: DiffStory PR Review Map
on:
  pull_request:
    types: [opened, synchronize, reopened]

permissions:
  contents: read
  pull-requests: write

jobs:
  review-map:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: BrianQaQ/diffstory@main
        with:
          no-llm: "true"
          lang: "en"
          fail-on: ""   # Optional: set "high" or "medium" to enforce CI quality gate
```

---

## Risk Radar Rules

DiffStory automatically flags high-signal review hazards without requiring an LLM:

- **Breaking API & Schema Contracts (`HIGH`)**: Required parameter changes, Python `*` keyword-only tightening, decorator removals (`@login_required`), dataclass/Pydantic field deletions, return-type/visibility breaks, and deleted public APIs (ignoring backward-compatible optional params, Python type-annotation additions, and Java/C++/Go param renames).
- **Untouched Callers with Line Numbers (`HIGH` / `MEDIUM`)**: Uses C-speed `git grep` + `git cat-file --batch` to surface untouched callers outside the diff (including renamed old module paths) with exact call-site line numbers.
- **Untested Public Logic (`MEDIUM`)**: Modified public callables with no corresponding unit or integration (`*IT`) test touched in the diff (without blaming enclosing classes for private-only edits).
- **Sensitive Patterns (`HIGH` / `MEDIUM`)**: Comment-stripped scan for `eval()`/`exec()`, `shell=True`/`Runtime.exec()`, disabled TLS verification (`verify=False` / `InsecureSkipVerify`), PEM private keys, SQL string interpolation, `innerHTML`, and leaked API tokens.
- **Safe Noise Folding**: Lockfiles (`package-lock.json`, `uv.lock`, `go.sum`), binaries, generated artifacts, and true formatting-only diffs (preserving Python/YAML indentation and string spaces) are automatically collapsed.

---

## Development & Testing

```bash
# Run full 6-layer deterministic offline test suite
pytest

# Lint & typecheck
ruff check src tests
mypy src
```

## License

Apache License 2.0. See [LICENSE](./LICENSE).
