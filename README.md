<h4 align="right"><strong>English</strong> | <a href="./README_zh.md">简体中文</a></h4>

# DiffStory

[![CI](https://github.com/BrianQaQ/diffstory/actions/workflows/ci.yml/badge.svg)](https://github.com/BrianQaQ/diffstory/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/diffstory-cli.svg)](https://pypi.org/project/diffstory-cli/)
[![Live Demo](https://img.shields.io/badge/demo-Try%20Interactive%20Report-30a46c.svg)](https://brianqaq.github.io/diffstory/)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-Apache%202.0-green.svg)](./LICENSE)
[![MCP Ready](https://img.shields.io/badge/MCP-diffstory%20mcp-a78bfa.svg)](#mcp-server-for-ai-coding-agents)

**Stop reading 30-file AI PRs alphabetically.**  
DiffStory turns any Git diff or Pull Request into a **zero-hallucination interactive impact map + step-by-step review story**, backed by deterministic AST static analysis, a zero-CLI local GUI (`diffstory ui`), and a built-in **MCP Server** (`diffstory mcp`) for AI coding agents.

> **[Try the Live Interactive Demo →](https://brianqaq.github.io/diffstory/)** *(zero install — drag the impact graph, toggle High-Risk Only, switch Unified/Split diff, and inspect breaking callers directly in your browser)*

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
# Install from PyPI (provides `diffstory`, `diffstory-ui`, and `diffstory-mcp` commands)
pip install diffstory-cli

# Or launch with zero install via uvx
uvx --from diffstory-cli diffstory ui

# Optional: enable native tree-sitter grammars
pip install "diffstory-cli[treesitter]"

# Or install latest main directly from GitHub
pip install "git+https://github.com/BrianQaQ/diffstory.git"
```

Run in any Git repository:

```bash
# 0. Launch the Zero-CLI Interactive Local GUI Workbench (visual repo/branch picker + Auto-Watch)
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

## MCP Server for AI Coding Agents

Give **Claude Code**, **Cursor**, **Windsurf**, or **Antigravity** a deterministic AST pre-PR guardrail so the agent catches breaking signatures, untouched callers, removed HTTP routes, destructive SQL migrations, and missing tests *before* asking you to review.

```bash
# Claude Code (one line)
claude mcp add diffstory -- diffstory mcp
```

Or add to your `mcp.json` (Cursor / Windsurf / Antigravity):

```json
{
  "mcpServers": {
    "diffstory": {
      "command": "diffstory",
      "args": ["mcp"]
    }
  }
}
```

Exposed MCP tools:
- `diffstory_analyze_diff` — Full AST & dependency impact walkthrough + untouched caller lines
- `diffstory_check_risks` — Deterministic pre-PR guardrail with `fail_on` (`high` / `medium` / `low`) & actionable fix list
- `diffstory_get_impact_graph` — Dependency graph + module clusters + topological reading order
- `diffstory_generate_report` — Generate offline interactive HTML or GitHub PR Markdown directly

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
- **API Route & Endpoint Contracts (`HIGH`)**: Removed or renamed HTTP endpoints across FastAPI/Flask (`@app.get`), Spring MVC (`@GetMapping`/`@RequestMapping`), Express/Hono, and Go routers.
- **Destructive Database Migrations (`HIGH`)**: `DROP TABLE/COLUMN`, `TRUNCATE TABLE`, Alembic `op.drop_table`/`op.drop_column`, and `ADD COLUMN ... NOT NULL` without `DEFAULT` in SQL/migration files.
- **New Required Environment Variables (`MEDIUM`)**: Newly added hard env lookups without fallback defaults (`os.environ["KEY"]`, Spring `@Value("${KEY}")`, unguarded `process.env.KEY`).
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
