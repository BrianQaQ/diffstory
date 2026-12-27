"""L6 End-to-End CLI tests across HTML, Markdown, JSON, and staged modes."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from typer.testing import CliRunner

from diffstory.cli import app
from tests.conftest import TempGitRepo

runner = CliRunner()


def test_cli_end_to_end_html_markdown_and_json(
    make_git_repo: Callable[[str], TempGitRepo],
    tmp_path: Path,
) -> None:
    repo = make_git_repo("e2e-java-repo")
    repo.write(
        "src/main/java/com/demo/UserService.java",
        """package com.demo;

public class UserService {
    public String findUser(String id) {
        return id;
    }
}
""",
    )
    repo.write(
        "src/test/java/com/demo/UserServiceTest.java",
        """package com.demo;

public class UserServiceTest {
    public void testFind() {}
}
""",
    )
    repo.write("package-lock.json", '{"version": 1}\n')
    repo.commit_all("initial")

    repo.checkout_new("feat/tenant")
    repo.write(
        "src/main/java/com/demo/UserService.java",
        """package com.demo;

public class UserService {
    public String findUser(String id, String tenantId) {
        return tenantId + ":" + id;
    }
}
""",
    )
    repo.write(
        "src/test/java/com/demo/UserServiceTest.java",
        """package com.demo;

public class UserServiceTest {
    public void testFind() {
        new UserService().findUser("1", "t1");
    }
}
""",
    )
    repo.write("package-lock.json", '{"version": 2}\n')
    repo.commit_all("feat: add tenantId parameter")

    # 1. HTML output
    html_file = tmp_path / "out.html"
    res_html = runner.invoke(
        app,
        ["main..HEAD", "--repo", str(repo.root), "--no-llm", "--format", "html", "-o", str(html_file)],
    )
    assert res_html.exit_code == 0, res_html.output
    assert html_file.is_file()
    html_text = html_file.read_text(encoding="utf-8")
    assert "DiffStory" in html_text
    assert "UserService.java" in html_text

    # 2. Markdown output (Chinese)
    res_md = runner.invoke(
        app,
        ["main..HEAD", "--repo", str(repo.root), "--no-llm", "--lang", "zh", "--format", "markdown"],
    )
    assert res_md.exit_code == 0, res_md.output
    assert "```mermaid" in res_md.stdout
    assert "package-lock.json" in res_md.stdout
    assert "风险雷达" in res_md.stdout

    # 3. JSON output
    res_json = runner.invoke(
        app,
        ["main..HEAD", "--repo", str(repo.root), "--no-llm", "--format", "json"],
    )
    assert res_json.exit_code == 0, res_json.output
    parsed = json.loads(res_json.stdout)
    assert parsed["stats"]["active_files"] == 2
    assert parsed["stats"]["noise_files"] == 1
    assert parsed["stats"]["breaking_changes"] >= 1
    assert parsed["grounding"]["mode"] == "static"


def test_cli_staged_mode_and_invalid_format(make_git_repo: Callable[[str], TempGitRepo]) -> None:
    repo = make_git_repo("staged-repo")
    repo.write("app.py", "def run() -> int:\n    return 1\n")
    repo.commit_all("init")

    repo.write("app.py", "def run(debug: bool = False) -> int:\n    return 2 if debug else 1\n")
    repo.stage("app.py")

    res = runner.invoke(app, ["--repo", str(repo.root), "--staged", "--no-llm", "--format", "json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["diff_spec"] == "--staged"
    assert data["stats"]["active_files"] == 1

    bad = runner.invoke(app, ["--repo", str(repo.root), "--format", "pdf"])
    assert bad.exit_code == 2


def test_cli_zh_summary_and_empty_diff_guidance(
    make_git_repo: Callable[[str], TempGitRepo],
    tmp_path: Path,
) -> None:
    """Verify Chinese CLI summary localization and actionable empty-diff guidance."""
    repo = make_git_repo("empty-cli-repo")
    repo.write("app.py", "x = 1\n")
    repo.commit_all("init")

    out_html = tmp_path / "empty.html"
    res = runner.invoke(
        app,
        ["HEAD..HEAD", "--repo", str(repo.root), "--no-llm", "--lang", "zh", "-o", str(out_html)],
    )
    assert res.exit_code == 0, res.output
    assert "核心文件" in res.output
    assert "报告已保存" in res.output
    assert "HEAD~1..HEAD" in res.output
    assert "--staged" in res.output


def test_cli_single_pass_multi_output_commit_flag_and_fail_on_gate(
    make_git_repo: Callable[[str], TempGitRepo],
    tmp_path: Path,
) -> None:
    """Verify single-pass `--also-*`, `--commit HEAD`, `--fail-on high`, and clean ConfigError exit."""
    repo = make_git_repo("cli-gate-repo")
    repo.write("src/api.py", "def charge(amount: int) -> int:\n    return amount\n")
    repo.commit_all("init")

    repo.write("src/api.py", "def charge(amount: int, currency: str) -> int:\n    return amount\n")
    repo.commit_all("feat: require currency param")

    out_html = tmp_path / "report.html"
    out_md = tmp_path / "report.md"
    out_json = tmp_path / "report.json"

    res = runner.invoke(
        app,
        [
            "--repo",
            str(repo.root),
            "--commit",
            "HEAD",
            "--no-llm",
            "--format",
            "html",
            "-o",
            str(out_html),
            "--also-markdown",
            str(out_md),
            "--also-json",
            str(out_json),
            "--fail-on",
            "high",
        ],
    )
    assert res.exit_code == 3, res.output
    assert out_html.is_file()
    assert out_md.is_file()
    assert out_json.is_file()
    assert "CI risk gate triggered" in res.output

    # Invalid .diffstory.yml exits cleanly with code 2 (no raw Python traceback)
    repo.write(".diffstory.yml", "lang: [broken\n")
    res_bad_cfg = runner.invoke(app, ["--repo", str(repo.root), "--commit", "HEAD"])
    assert res_bad_cfg.exit_code == 2
    assert "Config error:" in res_bad_cfg.output
    assert "Traceback" not in res_bad_cfg.output


def test_cli_rejects_conflicting_flags(make_git_repo: Callable[[str], TempGitRepo]) -> None:
    """Verify mutually exclusive CLI flag combinations fail fast with exit code 2."""
    repo = make_git_repo("cli-conflict-repo")
    repo.write("a.py", "x = 1\n")
    repo.commit_all("init")

    res_llm = runner.invoke(app, ["--repo", str(repo.root), "--llm", "--no-llm"])
    assert res_llm.exit_code == 2
    assert "--llm" in res_llm.output and "--no-llm" in res_llm.output

    res_stage = runner.invoke(app, ["--repo", str(repo.root), "--staged", "--unstaged"])
    assert res_stage.exit_code == 2
    assert "Conflicting diff sources" in res_stage.output

    res_commit = runner.invoke(app, ["--repo", str(repo.root), "--commit", "HEAD", "HEAD~1..HEAD"])
    assert res_commit.exit_code == 2
    assert "Conflicting diff sources" in res_commit.output


def test_cli_ui_subcommand_and_flag_dispatch(
    make_git_repo: Callable[[str], TempGitRepo],
    monkeypatch: object,
) -> None:
    """Verify `diffstory ui` and `diffstory --ui` dispatch to `serve_workbench` cleanly."""
    import pytest

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    repo = make_git_repo("cli-ui-repo")
    repo.write("a.py", "x = 1\n")
    repo.commit_all("init")

    calls: list[dict[str, object]] = []

    def fake_serve(
        repo_path: object,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        lang: str = "en",
        open_browser: bool = True,
    ) -> None:
        calls.append(
            {"repo": str(repo_path), "host": host, "port": port, "lang": lang, "open_browser": open_browser}
        )

    monkeypatch.setattr("diffstory.cli.serve_workbench", fake_serve)

    res1 = runner.invoke(app, ["ui", "--repo", str(repo.root), "--lang", "zh", "--port", "9123", "--no-open"])
    assert res1.exit_code == 0, res1.output
    assert calls[-1] == {
        "repo": str(repo.root),
        "host": "127.0.0.1",
        "port": 9123,
        "lang": "zh",
        "open_browser": False,
    }

    res2 = runner.invoke(app, ["--ui", "--repo", str(repo.root)])
    assert res2.exit_code == 0, res2.output
    assert calls[-1]["open_browser"] is True


def test_cli_mcp_subcommand_and_flag_dispatch(
    make_git_repo: Callable[[str], TempGitRepo],
    monkeypatch: object,
) -> None:
    """Verify `diffstory mcp`, `diffstory --mcp`, and `main_mcp()` dispatch to `serve_mcp_stdio`."""
    import pytest

    from diffstory.cli import main_mcp

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    repo = make_git_repo("cli-mcp-repo")
    repo.write("a.py", "x = 1\n")
    repo.commit_all("init")

    invocations: list[str] = []

    def fake_mcp() -> None:
        invocations.append("mcp")

    monkeypatch.setattr("diffstory.cli.serve_mcp_stdio", fake_mcp)

    res1 = runner.invoke(app, ["mcp", "--repo", str(repo.root)])
    assert res1.exit_code == 0, res1.output
    assert len(invocations) == 1

    res2 = runner.invoke(app, ["--mcp", "--repo", str(repo.root)])
    assert res2.exit_code == 0, res2.output
    assert len(invocations) == 2

    main_mcp()
    assert len(invocations) == 3
