"""Typer + Rich command-line interface for DiffStory."""

from __future__ import annotations

import json
import sys
import webbrowser
from pathlib import Path
from typing import Annotated

import typer
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from diffstory import __version__
from diffstory.config import ConfigError
from diffstory.git.runner import GitError, GitRunner
from diffstory.mcp_server import serve_mcp_stdio
from diffstory.models import ReviewStory, RiskSeverity
from diffstory.pipeline import run_pipeline
from diffstory.render.html_renderer import render_html
from diffstory.render.markdown_renderer import render_markdown
from diffstory.server import serve_workbench

_RISK_RANK: dict[RiskSeverity, int] = {
    RiskSeverity.HIGH: 3,
    RiskSeverity.MEDIUM: 2,
    RiskSeverity.LOW: 1,
    RiskSeverity.INFO: 0,
}

app = typer.Typer(
    name="diffstory",
    help="Turn any Git diff or PR into a zero-hallucination interactive impact map and step-by-step review story.",
    add_completion=False,
    no_args_is_help=False,
)


def _print_summary(console: Console, story: ReviewStory, output_path: Path | None) -> None:
    s = story.stats
    g = story.grounding
    is_zh = story.lang.lower().startswith("zh")
    backend_note = ", ".join(g.ast_backends) if g.ast_backends else ("仅 Diff" if is_zh else "diff-only")
    mode_tag = (
        f"[dim]{'LLM 校验' if is_zh else 'LLM'} ({g.provider}/{g.model}) · {backend_note}[/dim]"
        if g.mode == "llm"
        else f"[dim]{'静态 AST' if is_zh else 'Static AST'} ({backend_note})[/dim]"
    )

    console.print()
    console.print(
        f"[bold bright_white]DiffStory[/bold bright_white] [dim]v{__version__}[/dim]  "
        f"[bold blue]{story.repo_name}[/bold blue] [dim]· {story.diff_spec}[/dim]  {mode_tag}"
    )

    metrics = Table(box=box.ROUNDED, show_header=False, border_style="bright_black", pad_edge=True)
    metrics.add_column("Metric", style="dim")
    metrics.add_column("Value")
    metrics.add_column("Metric2", style="dim")
    metrics.add_column("Value2")
    if is_zh:
        metrics.add_row(
            "核心文件",
            f"[bold]{s.get('active_files', 0)}[/bold] ([green]+{s.get('additions', 0)}[/green] [red]-{s.get('deletions', 0)}[/red]，折叠 {s.get('noise_files', 0)} 噪音)",
            "AST 符号",
            f"[bold]{s.get('symbol_changes', 0)}[/bold] ([red]{s.get('breaking_changes', 0)} 处破坏性[/red])",
        )
        metrics.add_row(
            "变更影响图",
            f"[bold]{s.get('graph_nodes', 0)}[/bold] 节点 · [bold]{s.get('graph_edges', 0)}[/bold] 边",
            "阅读步骤",
            f"[bold]{s.get('steps', 0)}[/bold] 步 · [dim]{g.elapsed_seconds:.2f}s[/dim]",
        )
    else:
        metrics.add_row(
            "Active Files",
            f"[bold]{s.get('active_files', 0)}[/bold] ([green]+{s.get('additions', 0)}[/green] [red]-{s.get('deletions', 0)}[/red], {s.get('noise_files', 0)} noise)",
            "AST Symbols",
            f"[bold]{s.get('symbol_changes', 0)}[/bold] ([red]{s.get('breaking_changes', 0)} breaking[/red])",
        )
        metrics.add_row(
            "Impact Graph",
            f"[bold]{s.get('graph_nodes', 0)}[/bold] nodes · [bold]{s.get('graph_edges', 0)}[/bold] edges",
            "Review Steps",
            f"[bold]{s.get('steps', 0)}[/bold] steps · [dim]{g.elapsed_seconds:.2f}s[/dim]",
        )
    console.print(metrics)

    if story.risks:
        risk_title = f"[bold]{'风险雷达' if is_zh else 'Risk Radar'} ({len(story.risks)})[/bold]"
        risk_table = Table(
            title=risk_title,
            title_justify="left",
            box=box.SIMPLE_HEAD,
            border_style="bright_black",
            show_edge=False,
        )
        risk_table.add_column("级别" if is_zh else "Level", width=8)
        risk_table.add_column("风险提示" if is_zh else "Alert")
        risk_table.add_column("位置" if is_zh else "Location", style="dim")
        for risk in story.risks[:6]:
            style = (
                "bold red"
                if risk.severity == RiskSeverity.HIGH
                else "bold yellow"
                if risk.severity == RiskSeverity.MEDIUM
                else "cyan"
            )
            loc = f"{risk.file_path}:{risk.line}" if risk.line else risk.file_path
            risk_table.add_row(f"[{style}]{risk.severity.value.upper()}[/{style}]", risk.title, loc)
        console.print(risk_table)
        if len(story.risks) > 6:
            more_msg = (
                f"  [dim]... 报告中另有 {len(story.risks) - 6} 项风险告警[/dim]"
                if is_zh
                else f"  [dim]... and {len(story.risks) - 6} more risk alert(s) in the report[/dim]"
            )
            console.print(more_msg)
    else:
        clean_msg = (
            "  [green]✓ 风险雷达：未检测到风险告警[/green]"
            if is_zh
            else "  [green]✓ Risk Radar: 0 alerts detected[/green]"
        )
        console.print(clean_msg)

    if g.fallback_used:
        fb_prefix = "已回退至静态 AST 模式：" if is_zh else "Fell back to static AST mode:"
        console.print(f"  [yellow]! {fb_prefix}[/yellow] {g.fallback_reason}")

    if s.get("active_files", 0) == 0:
        if is_zh:
            tip = (
                "未检测到可审查的源码改动。如果改动已提交，请尝试 `diffstory HEAD~1..HEAD`；"
                "如果改动在暂存区，请使用 `diffstory --staged`。"
            )
        else:
            tip = (
                "No active source changes found. Try `diffstory HEAD~1..HEAD` for the latest commit, "
                "or `diffstory --staged` for staged changes."
            )
        console.print(f"  [yellow]i[/yellow] [dim]{tip}[/dim]")

    summary_title = "[bold]摘要[/bold]" if is_zh else "[bold]Summary[/bold]"
    console.print(Panel(story.tldr, title=summary_title, border_style="bright_black", box=box.ROUNDED))
    if output_path is not None:
        saved_lbl = "报告已保存：" if is_zh else "Report saved:"
        console.print(f"  [bold green]→[/bold green] {saved_lbl} [underline]{output_path.resolve()}[/underline]\n")


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"diffstory {__version__}")
        raise typer.Exit()


@app.command()
def run(
    diff_spec: Annotated[
        str | None,
        typer.Argument(help="Git diff specification (e.g. `main..HEAD`, `HEAD~3..HEAD`). Auto-detected if omitted."),
    ] = None,
    repo: Annotated[
        Path,
        typer.Option("--repo", "-C", help="Path to target Git repository."),
    ] = Path("."),
    commit: Annotated[
        str | None,
        typer.Option("--commit", "-c", help="Inspect a single commit revision (e.g. `HEAD`, `abc1234`)."),
    ] = None,
    staged: Annotated[
        bool,
        typer.Option("--staged", help="Analyze staged changes (`git diff --cached`)."),
    ] = False,
    unstaged: Annotated[
        bool,
        typer.Option("--unstaged", help="Analyze unstaged working-tree changes."),
    ] = False,
    pr: Annotated[
        int | None,
        typer.Option("--pr", help="Analyze a GitHub Pull Request number via `gh pr diff`."),
    ] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", "-f", help="Primary output format: `html`, `markdown`, or `json`."),
    ] = "html",
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Primary output file path. Use `-` to write to stdout."),
    ] = None,
    also_markdown: Annotated[
        Path | None,
        typer.Option("--also-markdown", help="Also write a PR Markdown summary from the same analysis pass."),
    ] = None,
    also_html: Annotated[
        Path | None,
        typer.Option("--also-html", help="Also write an offline HTML report from the same analysis pass."),
    ] = None,
    also_json: Annotated[
        Path | None,
        typer.Option("--also-json", help="Also write structured JSON output from the same analysis pass."),
    ] = None,
    open_browser: Annotated[
        bool | None,
        typer.Option("--open/--no-open", help="Automatically open generated HTML report or GUI in the browser."),
    ] = None,
    ui: Annotated[
        bool,
        typer.Option("--ui", help="Launch the zero-CLI interactive local GUI workbench (`diffstory ui`)."),
    ] = False,
    mcp: Annotated[
        bool,
        typer.Option("--mcp", help="Run DiffStory as an MCP stdio server for AI coding agents (`diffstory mcp`)."),
    ] = False,
    port: Annotated[
        int,
        typer.Option("--port", help="Local port for `diffstory ui` workbench server (default: 8765)."),
    ] = 8765,
    host: Annotated[
        str,
        typer.Option("--host", help="Bind host for `diffstory ui` workbench server (default: 127.0.0.1)."),
    ] = "127.0.0.1",
    llm: Annotated[
        bool,
        typer.Option("--llm", help="Explicitly opt into LLM narrative generation (default is offline static AST)."),
    ] = False,
    no_llm: Annotated[
        bool,
        typer.Option("--no-llm", help="Force deterministic offline static AST mode (zero external API calls)."),
    ] = False,
    provider: Annotated[
        str | None,
        typer.Option("--provider", help="LLM provider: `openai`, `anthropic`, `ollama`, or `none`."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="LLM model name (e.g. `gpt-4o-mini`, `qwen2.5-coder:14b`)."),
    ] = None,
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="Custom OpenAI-compatible or Ollama endpoint URL."),
    ] = None,
    lang: Annotated[
        str | None,
        typer.Option("--lang", help="Output language: `en` or `zh`."),
    ] = None,
    fail_on: Annotated[
        str | None,
        typer.Option("--fail-on", help="CI risk gate: exit with code 3 if alerts >= `high`, `medium`, or `low`."),
    ] = None,
    version: Annotated[
        bool,
        typer.Option("--version", "-V", callback=_version_callback, is_eager=True, help="Show version and exit."),
    ] = False,
) -> None:
    """Analyze a Git diff and produce an interactive impact map and review story."""
    # Support ergonomic `diffstory mcp` / `diffstory --mcp` for AI coding agents (Cursor, Claude Code, Antigravity)
    launch_mcp = mcp
    if not launch_mcp and diff_spec == "mcp":
        has_mcp_ref = False
        try:
            has_mcp_ref = GitRunner(repo).ref_exists("mcp")
        except GitError:
            has_mcp_ref = False
        if not has_mcp_ref:
            launch_mcp = True
            diff_spec = None

    if launch_mcp:
        serve_mcp_stdio()
        return

    # Support ergonomic `diffstory ui` (unless a literal Git ref named `ui` exists) as well as `diffstory --ui`
    launch_ui = ui
    if not launch_ui and diff_spec == "ui":
        has_ui_ref = False
        try:
            has_ui_ref = GitRunner(repo).ref_exists("ui")
        except GitError:
            has_ui_ref = False
        if not has_ui_ref:
            launch_ui = True
            diff_spec = None

    if launch_ui:
        should_open = True if open_browser is None else open_browser
        serve_workbench(
            repo,
            host=host,
            port=port,
            lang=(lang or "en").strip().lower(),
            open_browser=should_open,
        )
        return

    fmt = output_format.strip().lower()
    if fmt not in ("html", "markdown", "md", "json"):
        typer.echo(f"Error: Unsupported --format '{output_format}'. Choose html, markdown, or json.", err=True)
        raise typer.Exit(code=2)
    if fmt == "md":
        fmt = "markdown"

    fail_threshold: RiskSeverity | None = None
    if fail_on:
        raw_sev = fail_on.strip().lower()
        if raw_sev not in ("high", "medium", "low"):
            typer.echo(f"Error: Unsupported --fail-on '{fail_on}'. Choose high, medium, or low.", err=True)
            raise typer.Exit(code=2)
        fail_threshold = RiskSeverity(raw_sev)

    if llm and no_llm:
        typer.echo("Error: Cannot specify both --llm and --no-llm.", err=True)
        raise typer.Exit(code=2)

    active_sources: list[str] = []
    if diff_spec:
        active_sources.append(f"diff_spec '{diff_spec}'")
    if commit:
        active_sources.append("--commit")
    if staged:
        active_sources.append("--staged")
    if unstaged:
        active_sources.append("--unstaged")
    if pr is not None:
        active_sources.append("--pr")
    if len(active_sources) > 1:
        typer.echo(
            f"Error: Conflicting diff sources ({', '.join(active_sources)}). "
            "Specify only one of diff_spec, --commit, --staged, --unstaged, or --pr.",
            err=True,
        )
        raise typer.Exit(code=2)

    no_llm_arg: bool | None = True if no_llm else (False if llm else None)

    # Send Rich status messages to stderr when writing payload to stdout
    to_stdout = output is not None and str(output) == "-"
    if output is None and fmt in ("markdown", "json"):
        to_stdout = True

    console = Console(stderr=to_stdout)

    status_msg = (
        "正在解析 Git Diff 与 AST 影响图..."
        if (lang or "").lower().startswith("zh")
        else "Analyzing Git diff, AST symbols, and impact graph..."
    )

    try:
        with console.status(status_msg, spinner="dots"):
            _, story = run_pipeline(
                repo,
                diff_spec=diff_spec,
                commit=commit,
                staged=staged,
                unstaged=unstaged,
                pr_number=pr,
                lang=lang,
                no_llm=no_llm_arg,
                provider=provider,
                model=model,
                base_url=base_url,
            )
    except ConfigError as exc:
        err_prefix = "配置错误：" if (lang or "").lower().startswith("zh") else "Config error:"
        console.print(f"[bold red]{err_prefix}[/bold red] {exc}")
        raise typer.Exit(code=2) from exc
    except GitError as exc:
        err_prefix = "Git 错误：" if (lang or "").lower().startswith("zh") else "Git error:"
        console.print(f"[bold red]{err_prefix}[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    def _render_for(target_fmt: str) -> str:
        if target_fmt == "html":
            return render_html(story)
        if target_fmt == "markdown":
            return render_markdown(story)
        return json.dumps(story.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"

    # Write secondary formats from the exact same analyzed ReviewStory (zero double work / 1x LLM cost)
    for extra_path, extra_fmt in (
        (also_markdown, "markdown"),
        (also_html, "html"),
        (also_json, "json"),
    ):
        if extra_path is not None:
            extra_path.parent.mkdir(parents=True, exist_ok=True)
            extra_path.write_text(_render_for(extra_fmt), encoding="utf-8")

    rendered = _render_for(fmt)

    if to_stdout:
        sys.stdout.write(rendered)
    else:
        out_path = output or Path("diffstory-report.html")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        _print_summary(console, story, out_path)

        if fmt == "html" and bool(open_browser):
            webbrowser.open(out_path.resolve().as_uri())

    if fail_threshold is not None:
        breaching = [r for r in story.risks if _RISK_RANK[r.severity] >= _RISK_RANK[fail_threshold]]
        if breaching:
            is_zh = story.lang.lower().startswith("zh")
            msg = (
                f"CI 质量门禁触发：检测到 {len(breaching)} 项 >= {fail_threshold.value.upper()} 级别风险告警。"
                if is_zh
                else f"CI risk gate triggered: found {len(breaching)} alert(s) at or above {fail_threshold.value.upper()}."
            )
            console.print(f"[bold red]✗ {msg}[/bold red]")
            raise typer.Exit(code=3)


def main() -> None:
    """Console script entry point."""
    app()


def main_ui() -> None:
    """Direct console script entry point for `diffstory-ui`."""
    serve_workbench(".")


def main_mcp() -> None:
    """Direct console script entry point for `diffstory-mcp`."""
    serve_mcp_stdio()
