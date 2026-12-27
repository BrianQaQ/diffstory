"""Zero-dependency Model Context Protocol (MCP) server over JSON-RPC 2.0 stdio.

Allows AI coding agents (Cursor, Claude Code, Windsurf, Antigravity) to run deterministic
AST pre-PR guardrails, inspect impact graphs, catch untouched breaking callers, and
generate offline HTML / GitHub PR Markdown review maps before handing code to humans.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path, PurePosixPath
from typing import Any, TextIO

from diffstory import __version__
from diffstory.config import ConfigError
from diffstory.git.runner import GitError
from diffstory.models import ReviewStory, RiskSeverity
from diffstory.pipeline import run_pipeline
from diffstory.render.html_renderer import render_html
from diffstory.render.markdown_renderer import render_markdown

_MCP_PROTOCOL_VERSION = "2024-11-05"

_RISK_RANK: dict[RiskSeverity, int] = {
    RiskSeverity.HIGH: 3,
    RiskSeverity.MEDIUM: 2,
    RiskSeverity.LOW: 1,
    RiskSeverity.INFO: 0,
}

_TOOLS: list[dict[str, Any]] = [
    {
        "name": "diffstory_analyze_diff",
        "description": (
            "Run deterministic static AST & dependency impact analysis on a Git repository diff. "
            "Returns TL;DR, stats, breaking symbol changes, untouched external callers with exact "
            "file:line locations, Risk Radar alerts, and dependency-ordered review steps."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string", "description": "Path to local Git repository (default: '.')."},
                "diff_spec": {"type": "string", "description": "Git diff range, e.g. 'main..HEAD' or 'HEAD~2..HEAD'."},
                "commit": {"type": "string", "description": "Inspect a single commit SHA or ref (e.g. 'HEAD')."},
                "staged": {"type": "boolean", "description": "Analyze staged changes (`git diff --cached`)."},
                "unstaged": {"type": "boolean", "description": "Analyze unstaged working-tree changes."},
                "lang": {"type": "string", "enum": ["en", "zh"], "description": "Output language (default: 'en')."},
            },
        },
    },
    {
        "name": "diffstory_check_risks",
        "description": (
            "Pre-PR deterministic guardrail for AI coding agents. Evaluates breaking API changes, "
            "untouched external callers, API route removals, destructive SQL migrations, required env vars, "
            "untested public logic, and security patterns against a severity threshold ('high', 'medium', 'low')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string", "description": "Path to local Git repository (default: '.')."},
                "diff_spec": {"type": "string", "description": "Optional git diff spec (auto-detected if omitted)."},
                "staged": {"type": "boolean", "description": "Check staged changes only."},
                "unstaged": {"type": "boolean", "description": "Check unstaged working-tree changes only."},
                "fail_on": {
                    "type": "string",
                    "enum": ["high", "medium", "low"],
                    "description": "Minimum risk severity that fails the guardrail check (default: 'high').",
                },
                "lang": {"type": "string", "enum": ["en", "zh"], "description": "Output language (default: 'en')."},
            },
        },
    },
    {
        "name": "diffstory_get_impact_graph",
        "description": (
            "Extract the AST-verified file dependency graph, module clusters, untouched external callers, "
            "and topological reading order for the current Git diff."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string", "description": "Path to local Git repository (default: '.')."},
                "diff_spec": {"type": "string", "description": "Optional git diff range."},
                "staged": {"type": "boolean", "description": "Inspect staged changes."},
                "unstaged": {"type": "boolean", "description": "Inspect unstaged changes."},
            },
        },
    },
    {
        "name": "diffstory_generate_report",
        "description": (
            "Generate a self-contained offline interactive HTML report and/or GitHub PR Markdown review guide "
            "for the target Git diff."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string", "description": "Path to local Git repository (default: '.')."},
                "diff_spec": {"type": "string", "description": "Optional git diff range."},
                "staged": {"type": "boolean", "description": "Inspect staged changes."},
                "unstaged": {"type": "boolean", "description": "Inspect unstaged changes."},
                "format": {
                    "type": "string",
                    "enum": ["markdown", "html", "json"],
                    "description": "Report format (default: 'markdown').",
                },
                "output_path": {
                    "type": "string",
                    "description": "Optional file path to write the rendered report; if omitted for markdown/json, returns content inline.",
                },
                "lang": {"type": "string", "enum": ["en", "zh"], "description": "Output language (default: 'en')."},
            },
        },
    },
]


def _extract_untouched_callers(story: ReviewStory) -> list[dict[str, Any]]:
    nodes_by_id = {n.id: n for n in story.graph.nodes}
    callers: list[dict[str, Any]] = []
    for edge in story.graph.edges:
        src = nodes_by_id.get(edge.source)
        if src is not None and not src.is_in_diff:
            callers.append(
                {
                    "caller_file": edge.source,
                    "line": edge.line,
                    "target_file": edge.target,
                    "reason": edge.label,
                }
            )
    return callers


def _compute_module_clusters(story: ReviewStory) -> list[dict[str, Any]]:
    clusters: dict[str, dict[str, Any]] = {}
    for node in story.graph.nodes:
        parts = PurePosixPath(node.file_path.replace("\\", "/")).parts
        if len(parts) >= 3:
            key = "/".join(parts[:2])
        elif len(parts) == 2:
            key = parts[0]
        else:
            key = "root"
        entry = clusters.setdefault(
            key,
            {
                "module": key,
                "files": [],
                "in_diff_count": 0,
                "external_count": 0,
                "additions": 0,
                "deletions": 0,
                "highest_risk": None,
            },
        )
        entry["files"].append(node.file_path)
        if node.is_in_diff:
            entry["in_diff_count"] += 1
            entry["additions"] += node.additions
            entry["deletions"] += node.deletions
        else:
            entry["external_count"] += 1
        if node.risk_level is not None:
            cur = entry["highest_risk"]
            if cur is None or _RISK_RANK[node.risk_level] > _RISK_RANK[RiskSeverity(cur)]:
                entry["highest_risk"] = node.risk_level.value
    return sorted(clusters.values(), key=lambda c: (-c["in_diff_count"], c["module"]))


def _run_story_from_args(args: dict[str, Any]) -> ReviewStory:
    repo_path = Path(str(args.get("repo_path") or ".")).expanduser()
    diff_spec = str(args["diff_spec"]).strip() if args.get("diff_spec") else None
    commit = str(args["commit"]).strip() if args.get("commit") else None
    staged = bool(args.get("staged", False))
    unstaged = bool(args.get("unstaged", False))
    lang = str(args.get("lang") or "en").strip().lower()
    if lang not in ("en", "zh"):
        lang = "en"

    _, story = run_pipeline(
        repo_path,
        diff_spec=diff_spec,
        commit=commit,
        staged=staged,
        unstaged=unstaged,
        lang=lang,
        no_llm=True,
    )
    return story


def _call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "diffstory_analyze_diff":
        story = _run_story_from_args(arguments)
        breaking = [
            {
                "file_path": n.file_path,
                "symbol": sc.qualified_name,
                "line": sc.start_line,
                "old_signature": sc.old_signature,
                "new_signature": sc.new_signature,
                "detail": sc.detail,
            }
            for n in story.graph.nodes
            for sc in n.symbol_changes
            if sc.is_breaking
        ]
        return {
            "repo_name": story.repo_name,
            "diff_spec": story.diff_spec,
            "tldr": story.tldr,
            "stats": story.stats,
            "breaking_changes": breaking,
            "untouched_callers": _extract_untouched_callers(story),
            "risks": [r.model_dump(mode="json") for r in story.risks],
            "reading_order": story.graph.reading_order,
            "steps": [
                {
                    "index": st.index,
                    "category": st.category,
                    "title": st.title,
                    "summary": st.summary,
                    "files": st.files,
                    "symbols": st.symbols,
                    "review_checkpoints": st.review_checkpoints,
                }
                for st in story.steps
            ],
        }

    if name == "diffstory_check_risks":
        story = _run_story_from_args(arguments)
        raw_gate = str(arguments.get("fail_on") or "high").strip().lower()
        if raw_gate not in ("high", "medium", "low"):
            raise ValueError(f"Unsupported fail_on threshold '{raw_gate}'. Use high, medium, or low.")
        gate = RiskSeverity(raw_gate)
        breaching = [r for r in story.risks if _RISK_RANK[r.severity] >= _RISK_RANK[gate]]
        untouched = _extract_untouched_callers(story)
        action_items: list[str] = []
        for caller in untouched:
            loc = f"{caller['caller_file']}:{caller['line']}" if caller["line"] else caller["caller_file"]
            action_items.append(
                f"Verify untouched caller `{loc}` ({caller['reason']}) impacted by `{caller['target_file']}`."
            )
        for r in breaching[:10]:
            loc = f"{r.file_path}:{r.line}" if r.line else r.file_path
            action_items.append(f"[{r.severity.value.upper()}] {r.title} at `{loc}` — {r.description}")
        return {
            "passed": len(breaching) == 0,
            "gate_threshold": gate.value,
            "breaching_count": len(breaching),
            "high_count": sum(1 for r in story.risks if r.severity == RiskSeverity.HIGH),
            "medium_count": sum(1 for r in story.risks if r.severity == RiskSeverity.MEDIUM),
            "untouched_callers": untouched,
            "risks": [r.model_dump(mode="json") for r in story.risks],
            "action_items": action_items,
        }

    if name == "diffstory_get_impact_graph":
        story = _run_story_from_args(arguments)
        return {
            "repo_name": story.repo_name,
            "diff_spec": story.diff_spec,
            "reading_order": story.graph.reading_order,
            "module_clusters": _compute_module_clusters(story),
            "nodes": [
                {
                    "id": n.id,
                    "label": n.label,
                    "file_path": n.file_path,
                    "kind": n.kind.value,
                    "is_in_diff": n.is_in_diff,
                    "risk_level": n.risk_level.value if n.risk_level else None,
                    "additions": n.additions,
                    "deletions": n.deletions,
                    "step_index": n.step_index,
                }
                for n in story.graph.nodes
            ],
            "edges": [e.model_dump(mode="json") for e in story.graph.edges],
        }

    if name == "diffstory_generate_report":
        story = _run_story_from_args(arguments)
        fmt = str(arguments.get("format") or "markdown").strip().lower()
        if fmt not in ("markdown", "html", "json"):
            raise ValueError(f"Unsupported report format '{fmt}'. Choose markdown, html, or json.")
        if fmt == "html":
            rendered = render_html(story)
        elif fmt == "markdown":
            rendered = render_markdown(story)
        else:
            rendered = json.dumps(story.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"

        raw_out = arguments.get("output_path")
        if raw_out:
            out_path = Path(str(raw_out)).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered, encoding="utf-8")
            return {
                "format": fmt,
                "output_path": str(out_path),
                "bytes": len(rendered.encode("utf-8")),
                "tldr": story.tldr,
                "stats": story.stats,
            }
        if fmt == "html":
            return {
                "format": "html",
                "tldr": story.tldr,
                "stats": story.stats,
                "note": "Pass `output_path` to save the self-contained HTML report to disk.",
            }
        return {
            "format": fmt,
            "tldr": story.tldr,
            "content": rendered,
        }

    raise KeyError(f"Unknown MCP tool: {name}")


def handle_jsonrpc_message(message: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 MCP message and return a response dict (or None for notifications)."""
    msg_id = message.get("id")
    method = message.get("method")
    raw_params = message.get("params")
    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

    # Notifications (no id) require no response
    if msg_id is None and isinstance(method, str) and method.startswith("notifications/"):
        return None

    if not isinstance(method, str):
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32600, "message": "Invalid Request: missing method"},
        }

    if method == "initialize":
        req_ver = params.get("protocolVersion")
        proto = req_ver if isinstance(req_ver, str) and req_ver else _MCP_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "diffstory", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": _TOOLS}}

    if method == "tools/call":
        tool_name = params.get("name")
        raw_tool_args = params.get("arguments")
        tool_args: dict[str, Any] = raw_tool_args if isinstance(raw_tool_args, dict) else {}
        if not isinstance(tool_name, str) or not tool_name:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "Missing tool name in tools/call"},
            }
        try:
            result_data = _call_tool(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result_data, ensure_ascii=False, indent=2),
                        }
                    ],
                    "isError": False,
                },
            }
        except KeyError as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": str(exc)},
            }
        except (GitError, ConfigError, ValueError, OSError) as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": f"DiffStory error: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_mcp_stdio(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> None:
    """Run the DiffStory MCP server reading newline-delimited JSON-RPC from stdio."""
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            out_stream.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
            out_stream.flush()
            continue

        if not isinstance(parsed, dict):
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: JSON message must be an object"},
            }
            out_stream.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
            out_stream.flush()
            continue

        resp = handle_jsonrpc_message(parsed)
        if resp is not None:
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()
