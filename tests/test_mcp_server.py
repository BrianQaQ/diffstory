"""L8 Tests: Zero-dependency MCP server JSON-RPC 2.0 protocol, all 4 tools, and stdio NDJSON loop."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from pathlib import Path

from diffstory import __version__
from diffstory.mcp_server import handle_jsonrpc_message, serve_mcp_stdio
from tests.conftest import TempGitRepo


def test_mcp_handshake_ping_list_and_protocol_errors() -> None:
    """Verify MCP initialize, notification silence, ping, tools/list, and JSON-RPC error codes."""
    init_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "test", "version": "1.0"}},
        }
    )
    assert init_resp is not None
    assert init_resp["id"] == 1
    assert init_resp["result"]["protocolVersion"] == "2024-11-05"
    assert init_resp["result"]["serverInfo"] == {"name": "diffstory", "version": __version__}

    # Notifications (no id) must return None (no wire response)
    notif = handle_jsonrpc_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert notif is None

    ping_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping_resp == {"jsonrpc": "2.0", "id": 2, "result": {}}

    list_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert list_resp is not None
    tool_names = [t["name"] for t in list_resp["result"]["tools"]]
    assert tool_names == [
        "diffstory_analyze_diff",
        "diffstory_check_risks",
        "diffstory_get_impact_graph",
        "diffstory_generate_report",
    ]
    for tool in list_resp["result"]["tools"]:
        assert tool["inputSchema"]["type"] == "object"

    # Unknown method -> -32601
    unknown_method = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
    assert unknown_method is not None
    assert unknown_method["error"]["code"] == -32601

    # Missing method -> -32600
    no_method = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 5})
    assert no_method is not None
    assert no_method["error"]["code"] == -32600

    # Unknown tool -> -32602
    unknown_tool = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "diffstory_nonexistent", "arguments": {}}}
    )
    assert unknown_tool is not None
    assert unknown_tool["error"]["code"] == -32602


def test_mcp_all_four_tools_end_to_end(
    make_git_repo: Callable[[str], TempGitRepo],
    tmp_path: Path,
) -> None:
    """Exercise all 4 MCP tools against a real Git diff with breaking callers & outage risks."""
    repo = make_git_repo("mcp-e2e-repo")
    repo.write(
        "src/core/billing.py",
        """def charge(amount: float) -> float:
    return amount
""",
    )
    repo.write(
        "src/jobs/nightly.py",
        """from src.core.billing import charge

def run_job() -> float:
    return charge(42.0)
""",
    )
    repo.write(
        "src/api/routes.py",
        """class App:
    def get(self, p: str):
        return lambda f: f

app = App()

@app.get("/api/v1/charge")
def get_charge() -> dict[str, int]:
    return {"ok": 1}
""",
    )
    repo.commit_all("init")

    repo.checkout_new("feat/mcp-guard")
    # Breaking signature on `charge` (while `src/jobs/nightly.py` stays UNTOUCHED!),
    # plus removed API route, required env var, and destructive SQL migration
    repo.write(
        "src/core/billing.py",
        """import os

def charge(amount: float, currency: str) -> float:
    _ = os.environ["BILLING_SIGNING_SECRET"]
    return amount
""",
    )
    repo.write(
        "src/api/routes.py",
        """class App:
    def get(self, p: str):
        return lambda f: f

app = App()

@app.get("/api/v2/charge")
def get_charge() -> dict[str, int]:
    return {"ok": 2}
""",
    )
    repo.write(
        "migrations/002_drop_old.sql",
        "ALTER TABLE invoices DROP COLUMN legacy_ref;\n",
    )
    repo.commit_all("feat: breaking billing + v2 route + drop column")

    def call_tool(tool_name: str, arguments: dict[str, object]) -> dict[str, object]:
        resp = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            }
        )
        assert resp is not None
        assert resp["result"]["isError"] is False
        text = resp["result"]["content"][0]["text"]
        parsed: dict[str, object] = json.loads(text)
        return parsed

    # 1. diffstory_analyze_diff
    analysis = call_tool("diffstory_analyze_diff", {"repo_path": str(repo.root), "diff_spec": "main..HEAD"})
    assert analysis["repo_name"] == "mcp-e2e-repo"
    untouched = analysis["untouched_callers"]
    assert isinstance(untouched, list)
    assert any(c["caller_file"] == "src/jobs/nightly.py" and c["line"] == 4 for c in untouched)
    risk_cats = {r["category"] for r in analysis["risks"]}  # type: ignore[index]
    assert {"breaking_signature", "api_route_change", "destructive_migration", "env_var_contract"}.issubset(risk_cats)

    # 2. diffstory_check_risks (fails on high)
    gate = call_tool(
        "diffstory_check_risks",
        {"repo_path": str(repo.root), "diff_spec": "main..HEAD", "fail_on": "high"},
    )
    assert gate["passed"] is False
    assert int(gate["high_count"]) >= 3  # type: ignore[arg-type]
    assert any("src/jobs/nightly.py:4" in item for item in gate["action_items"])  # type: ignore[attr-defined]

    # Clean empty diff passes guardrail
    clean_gate = call_tool(
        "diffstory_check_risks",
        {"repo_path": str(repo.root), "diff_spec": "HEAD..HEAD", "fail_on": "low"},
    )
    assert clean_gate["passed"] is True

    # 3. diffstory_get_impact_graph (includes module_clusters)
    graph = call_tool("diffstory_get_impact_graph", {"repo_path": str(repo.root), "diff_spec": "main..HEAD"})
    modules = {c["module"] for c in graph["module_clusters"]}  # type: ignore[index]
    assert "src/core" in modules
    assert "src/jobs" in modules
    assert "migrations" in modules

    # 4. diffstory_generate_report (inline markdown + saved HTML)
    md_rep = call_tool(
        "diffstory_generate_report",
        {"repo_path": str(repo.root), "diff_spec": "main..HEAD", "format": "markdown", "lang": "zh"},
    )
    assert "```mermaid" in str(md_rep["content"])

    html_out = tmp_path / "mcp-report.html"
    html_rep = call_tool(
        "diffstory_generate_report",
        {
            "repo_path": str(repo.root),
            "diff_spec": "main..HEAD",
            "format": "html",
            "output_path": str(html_out),
        },
    )
    assert html_out.is_file()
    assert int(html_rep["bytes"]) > 10000  # type: ignore[arg-type]
    assert "innerHTML" not in html_out.read_text(encoding="utf-8")

    # Invalid repo returns MCP tool isError=True cleanly (does not crash server)
    err_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "diffstory_check_risks", "arguments": {"repo_path": str(tmp_path / "missing-dir")}},
        }
    )
    assert err_resp is not None
    assert err_resp["result"]["isError"] is True


def test_mcp_stdio_ndjson_roundtrip() -> None:
    """Verify `serve_mcp_stdio` streams NDJSON responses and recovers from malformed input lines."""
    lines = [
        "",
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        "{not valid json",
        json.dumps([1, 2, 3]),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
    ]
    in_buf = io.StringIO("\n".join(lines) + "\n")
    out_buf = io.StringIO()

    serve_mcp_stdio(stdin=in_buf, stdout=out_buf)
    responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]

    # Notification produces no output -> 4 total responses
    assert len(responses) == 4
    assert responses[0]["id"] == 1
    assert responses[0]["result"]["serverInfo"]["name"] == "diffstory"
    assert responses[1]["error"]["code"] == -32700
    assert responses[2]["error"]["code"] == -32600
    assert responses[3] == {"jsonrpc": "2.0", "id": 2, "result": {}}
