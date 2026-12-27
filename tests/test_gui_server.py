"""L7 Tests: Local GUI workbench server APIs, CSRF/Origin security, live analysis, and offline export."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

from diffstory.server import (
    WorkbenchState,
    _inspect_repo_info,
    _list_directory_entries,
    _WorkbenchHandler,
)
from tests.conftest import TempGitRepo


def _dispatch_http(
    state: WorkbenchState,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    port: int = 8765,
) -> tuple[int, str, dict[str, str]]:
    """Invoke `_WorkbenchHandler` directly over in-memory byte streams (works in strict offline sandboxes)."""
    body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else b""
    req_headers = dict(headers or {})
    if payload is not None:
        req_headers.setdefault("Content-Type", "application/json")
        req_headers["Content-Length"] = str(len(body_bytes))

    header_lines = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{port}"]
    for k, v in req_headers.items():
        header_lines.append(f"{k}: {v}")
    raw_req = ("\r\n".join(header_lines) + "\r\n\r\n").encode("utf-8") + body_bytes

    rfile = io.BytesIO(raw_req)
    wfile = io.BytesIO()

    class _FakeSocket:
        def makefile(self, mode: str, *_args: object, **_kwargs: object) -> io.BytesIO:
            return rfile if "r" in mode else wfile

        def sendall(self, data: bytes) -> None:
            wfile.write(data)

    fake_server = SimpleNamespace(wb_state=state, server_port=port)
    _WorkbenchHandler(_FakeSocket(), ("127.0.0.1", 55555), fake_server)  # type: ignore[arg-type]

    raw_resp = wfile.getvalue()
    head_bytes, _, resp_body = raw_resp.partition(b"\r\n\r\n")
    status_line, _, hdr_block = head_bytes.partition(b"\r\n")
    status_code = int(status_line.split()[1])
    parsed_hdrs = BytesParser().parsebytes(hdr_block)
    return status_code, resp_body.decode("utf-8"), dict(parsed_hdrs.items())


def test_repo_info_and_fs_dirs_helpers(
    make_git_repo: Callable[[str], TempGitRepo],
    tmp_path: Path,
) -> None:
    """Test repo metadata & directory browser helpers cleanly across restricted folders."""
    repo = make_git_repo("gui-helper-repo")
    repo.write("src/app.py", "def run(x: int) -> int:\n    return x\n")
    repo.commit_all("init")
    repo.checkout_new("feat/gui")
    repo.write("src/app.py", "def run(x: int, strict: bool) -> int:\n    return x\n")
    repo.stage("src/app.py")

    state_dir = tmp_path / "state"
    info = _inspect_repo_info(repo.root, state_dir)
    assert info["repo_name"] == "gui-helper-repo"
    assert info["current_branch"] == "feat/gui"
    assert "main" in info["branches"]
    assert "feat/gui" in info["branches"]
    assert info["has_staged"] is True
    assert len(info["recent_commits"]) == 1
    assert str(repo.root.resolve()) in info["recent_repos"]

    # Directory browser finds the git repo inside its parent folder without failing on protected dirs
    listing = _list_directory_entries(str(repo.root.parent), repo.root.parent)
    matched = [e for e in listing["entries"] if e["name"] == "gui-helper-repo"]
    assert len(matched) == 1
    assert matched[0]["is_git_repo"] is True

    # Launching outside a Git repo gracefully produces a welcome story instead of crashing
    non_git = tmp_path / "not-a-repo"
    non_git.mkdir()
    wb = WorkbenchState(non_git, lang="zh", state_dir=state_dir)
    assert wb.current_repo is None
    assert wb.latest_story is not None
    assert "Git 仓库" in wb.latest_story.tldr


def test_live_workbench_http_server_security_analyze_export_and_save_config(
    make_git_repo: Callable[[str], TempGitRepo],
    tmp_path: Path,
) -> None:
    """Exercise full local HTTP API: CSRF guard, Origin guard, live analyze, offline export, and YAML save."""
    repo = make_git_repo("gui-live-repo")
    repo.write("src/core.py", "def calc(a: int) -> int:\n    return a + 1\n")
    repo.commit_all("init")
    repo.checkout_new("feat/breaking")
    repo.write("src/core.py", "def calc(a: int, b: int) -> int:\n    return a + b\n")
    repo.commit_all("feat: add required param b")

    state = WorkbenchState(repo.root, lang="en", state_dir=tmp_path / "gui_state")
    token = state.token

    # 1. GET / serves GUI HTML embedding gui_context + session token
    status, html_body, _ = _dispatch_http(state, "GET", "/")
    assert status == 200
    assert "DiffStory" in html_body
    assert token in html_body
    assert "innerHTML" not in html_body

    # 2. Missing session token -> 403 Forbidden
    st_no_tok, _, _ = _dispatch_http(state, "GET", "/api/repo-info")
    assert st_no_tok == 403

    # 3. Cross-origin request even with valid token -> 403 Forbidden
    st_evil_origin, _, _ = _dispatch_http(
        state,
        "GET",
        "/api/repo-info",
        headers={"X-DiffStory-Token": token, "Origin": "https://evil.example.com"},
    )
    assert st_evil_origin == 403

    auth_headers = {"X-DiffStory-Token": token, "Origin": "http://127.0.0.1:8765"}

    # 4. Valid GET /api/repo-info returns branch list & commits
    st_info, body_info, _ = _dispatch_http(state, "GET", "/api/repo-info", headers=auth_headers)
    assert st_info == 200
    info = json.loads(body_info)
    assert "main" in info["branches"]
    assert "feat/breaking" in info["branches"]

    # 5. Live POST /api/analyze switching to Chinese & explicit branch compare
    st_an, body_an, _ = _dispatch_http(
        state,
        "POST",
        "/api/analyze",
        headers=auth_headers,
        payload={
            "repo": str(repo.root),
            "mode": "branch",
            "base_ref": "main",
            "head_ref": "feat/breaking",
            "lang": "zh",
            "llm_enabled": False,
        },
    )
    assert st_an == 200
    an_data = json.loads(body_an)
    assert an_data["story"]["lang"] == "zh"
    assert an_data["story"]["stats"]["breaking_changes"] >= 1
    assert an_data["story"]["repo_root"] == str(repo.root.resolve())

    # 6. POST /api/export/html returns 100% standalone offline HTML WITHOUT session token
    st_exp, exp_html, exp_hdrs = _dispatch_http(
        state,
        "POST",
        "/api/export/html",
        headers=auth_headers,
        payload={},
    )
    assert st_exp == 200
    assert token not in exp_html
    assert '"gui_context"' not in exp_html
    assert "attachment" in exp_hdrs.get("Content-Disposition", "")

    # 7. POST /api/save-config writes `.diffstory.yml` and NEVER writes secrets
    st_save, body_save, _ = _dispatch_http(
        state,
        "POST",
        "/api/save-config",
        headers=auth_headers,
        payload={
            "repo": str(repo.root),
            "lang": "zh",
            "base_branch": "main",
            "ignore_patterns": ["*.snap"],
            "risk_rules": {"warn_untested_public_api": True, "warn_sensitive_patterns": True},
            "llm": {
                "enabled": False,
                "provider": "ollama",
                "model": "qwen2.5-coder:7b",
                "base_url": "http://127.0.0.1:11434",
                "api_key": "SHOULD_NEVER_BE_WRITTEN",
            },
        },
    )
    assert st_save == 200
    assert json.loads(body_save)["ok"] is True
    written_text = (repo.root / ".diffstory.yml").read_text(encoding="utf-8")
    assert "SHOULD_NEVER_BE_WRITTEN" not in written_text
    written_yaml = yaml.safe_load(written_text)
    assert written_yaml["lang"] == "zh"
    assert written_yaml["ignore_patterns"] == ["*.snap"]


def test_watch_signature_endpoint_tracks_dirty_file_saves_and_commits(
    make_git_repo: Callable[[str], TempGitRepo],
    tmp_path: Path,
) -> None:
    """Verify `GET /api/watch-signature` requires auth and changes on dirty-file saves & commits."""
    repo = make_git_repo("gui-watch-repo")
    repo.write("src/app.py", "def hello() -> str:\n    return 'v1'\n")
    repo.commit_all("init")

    state = WorkbenchState(repo.root, lang="en", state_dir=tmp_path / "watch_state")
    auth_headers = {"X-DiffStory-Token": state.token, "Origin": "http://127.0.0.1:8765"}

    # Missing token -> 403
    st_unauth, _, _ = _dispatch_http(state, "GET", "/api/watch-signature")
    assert st_unauth == 403

    st1, body1, _ = _dispatch_http(state, "GET", "/api/watch-signature", headers=auth_headers)
    assert st1 == 200
    sig1 = json.loads(body1)["signature"]

    # First working-tree edit changes signature
    repo.write("src/app.py", "def hello() -> str:\n    return 'v2-dirty'\n")
    st2, body2, _ = _dispatch_http(state, "GET", "/api/watch-signature", headers=auth_headers)
    assert st2 == 200
    sig2 = json.loads(body2)["signature"]
    assert sig2 != sig1

    # Second edit to the ALREADY-DIRTY file (same `git status --porcelain`) MUST still change signature!
    repo.write("src/app.py", "def hello() -> str:\n    return 'v3-dirty-longer-payload'\n")
    st3, body3, _ = _dispatch_http(state, "GET", "/api/watch-signature", headers=auth_headers)
    assert st3 == 200
    sig3 = json.loads(body3)["signature"]
    assert sig3 != sig2

    # Committing changes HEAD OID -> changes signature again
    repo.commit_all("feat: update hello")
    st4, body4, _ = _dispatch_http(state, "GET", "/api/watch-signature", headers=auth_headers)
    assert st4 == 200
    sig4 = json.loads(body4)["signature"]
    assert sig4 != sig3
