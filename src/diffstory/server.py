"""Zero-dependency local HTTP workbench server powering `diffstory ui`.

Bound strictly to loopback with per-session CSRF token + Origin validation so
developers can switch repos, branches, commits, PRs, and visual settings entirely in the GUI.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import subprocess
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import yaml

from diffstory.config import ConfigError, DiffStoryConfig, LlmConfig, RiskRulesConfig, load_config
from diffstory.git.runner import GitError, GitRunner
from diffstory.models import ReviewStory
from diffstory.narrator.provider import LlmClient, LlmProviderError
from diffstory.pipeline import run_pipeline
from diffstory.render.html_renderer import render_html
from diffstory.render.markdown_renderer import render_markdown

_MAX_REQUEST_BYTES = 1_000_000
_MAX_RECENT_REPOS = 12


def _default_state_dir() -> Path:
    return Path.home() / ".diffstory"


def _load_recent_repos(state_dir: Path) -> list[str]:
    path = state_dir / "recent_repos.json"
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [str(p) for p in raw if isinstance(p, str) and Path(p).is_dir()][:_MAX_RECENT_REPOS]
    except (OSError, ValueError):
        pass
    return []


def _record_recent_repo(state_dir: Path, repo_root: Path) -> list[str]:
    resolved = str(repo_root.resolve())
    existing = _load_recent_repos(state_dir)
    updated = [resolved, *[p for p in existing if p != resolved]][:_MAX_RECENT_REPOS]
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "recent_repos.json").write_text(
            json.dumps(updated, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass
    return updated


def _public_config_dict(cfg: DiffStoryConfig) -> dict[str, Any]:
    """Serialize config for GUI display without leaking raw API keys."""
    return {
        "lang": cfg.lang,
        "base_branch": cfg.base_branch,
        "ignore_patterns": list(cfg.ignore_patterns),
        "risk_rules": cfg.risk_rules.model_dump(),
        "llm": {
            "enabled": cfg.llm.enabled,
            "provider": cfg.llm.provider,
            "model": cfg.llm.model,
            "base_url": cfg.llm.base_url,
            "has_api_key": bool(cfg.llm.api_key),
        },
    }


def _compute_watch_signature(repo_path: Path) -> str:
    """Compute a fast fingerprint of HEAD + index + working-tree file mtimes for Auto-Watch."""
    git = GitRunner(repo_path)
    head_oid = git._resolve_oid("HEAD") or "unborn"
    status_proc = git._run(["status", "--porcelain=v1"], check=False)
    status_txt = status_proc.stdout if status_proc.returncode == 0 else ""

    h = hashlib.sha1()
    h.update(head_oid.encode("utf-8"))
    h.update(b"\n")
    h.update(status_txt.encode("utf-8"))

    # Include mtime_ns + size of dirty/untracked files so saving an already-dirty file triggers refresh
    for line in status_txt.splitlines()[:120]:
        if len(line) < 4:
            continue
        rel = line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        rel = rel.strip('"')
        safe_p = git._safe_worktree_path(rel)
        if safe_p is not None:
            try:
                st = safe_p.stat()
                h.update(f"{rel}:{st.st_mtime_ns}:{st.st_size}\n".encode())
            except OSError:
                pass
    return h.hexdigest()


def _inspect_repo_info(repo_path: Path, state_dir: Path) -> dict[str, Any]:
    git = GitRunner(repo_path)
    recent = _record_recent_repo(state_dir, git.repo_root)
    try:
        cfg = load_config(git.repo_root)
    except ConfigError:
        cfg = DiffStoryConfig()
    status = git.working_tree_status()
    return {
        "repo_root": str(git.repo_root),
        "repo_name": git.repo_name,
        "current_branch": git.current_branch(),
        "default_base": git.detect_base_branch(cfg.base_branch),
        "branches": git.list_branches(),
        "recent_commits": git.list_recent_commits(),
        "has_staged": status["has_staged"],
        "has_unstaged": status["has_unstaged"],
        "recent_repos": recent,
        "config": _public_config_dict(cfg),
    }


def _list_directory_entries(raw_path: str | None, fallback_dir: Path) -> dict[str, Any]:
    """List subdirectories of a local path and flag Git repositories for visual browsing."""
    target = Path(raw_path).expanduser().resolve() if raw_path else fallback_dir.resolve()
    if not target.exists() or not target.is_dir():
        target = fallback_dir.resolve()
        if not target.exists():
            target = Path.home().resolve()

    entries: list[dict[str, Any]] = []
    try:
        children = list(target.iterdir())
    except OSError:
        children = []

    def _safe_is_dir(p: Path) -> bool:
        try:
            return p.is_dir()
        except OSError:
            return False

    def _safe_has_git(p: Path) -> bool:
        try:
            return (p / ".git").exists()
        except OSError:
            return False

    for child in sorted(children, key=lambda p: (not _safe_has_git(p), p.name.lower())):
        if child.name.startswith(".") and child.name != ".gemini":
            continue
        if not _safe_is_dir(child):
            continue
        entries.append(
            {
                "name": child.name,
                "path": str(child),
                "is_git_repo": _safe_has_git(child),
            }
        )
        if len(entries) >= 120:
            break

    home = Path.home().resolve()
    bookmarks: list[dict[str, str]] = []
    for label, cand in (
        ("Home", home),
        ("Downloads", home / "Downloads"),
        ("Projects", home / "Projects"),
        ("Desktop", home / "Desktop"),
        ("Documents", home / "Documents"),
    ):
        if _safe_is_dir(cand):
            bookmarks.append({"label": label, "path": str(cand)})

    parent = str(target.parent) if target.parent != target else None
    return {
        "current": str(target),
        "parent": parent,
        "is_git_repo": _safe_has_git(target),
        "entries": entries,
        "bookmarks": bookmarks,
    }


def _empty_welcome_story(initial_dir: Path, lang: str) -> ReviewStory:
    is_zh = lang.lower().startswith("zh")
    return ReviewStory(
        repo_name=initial_dir.name or "workspace",
        repo_root="",
        diff_spec="select-repo",
        lang="zh" if is_zh else "en",
        tldr=(
            "当前目录不是 Git 仓库，请点击顶部「切换仓库」选择本地项目开始可视化审查。"
            if is_zh
            else "Current folder is not a Git repository. Click the repository selector above to choose a local Git repo."
        ),
        stats={
            "total_files": 0,
            "active_files": 0,
            "noise_files": 0,
            "additions": 0,
            "deletions": 0,
            "symbol_changes": 0,
            "breaking_changes": 0,
            "risks_total": 0,
            "risks_high": 0,
            "steps": 0,
            "graph_nodes": 0,
            "graph_edges": 0,
        },
    )


class WorkbenchState:
    """Thread-safe shared state for the local DiffStory GUI server."""

    def __init__(
        self,
        initial_repo: Path,
        *,
        lang: str = "en",
        state_dir: Path | None = None,
    ) -> None:
        self.lock = threading.Lock()
        self.token = secrets.token_hex(24)
        self.initial_dir = initial_repo.resolve()
        self.state_dir = state_dir or _default_state_dir()
        self.lang = lang
        self.current_repo: Path | None = None
        self.latest_story: ReviewStory | None = None

        try:
            git = GitRunner(self.initial_dir)
            self.current_repo = git.repo_root
            _record_recent_repo(self.state_dir, git.repo_root)
            _, story = run_pipeline(git.repo_root, lang=lang, no_llm=True)
            self.latest_story = story
        except (GitError, ConfigError):
            self.latest_story = _empty_welcome_story(self.initial_dir, lang)


class WorkbenchHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], state: WorkbenchState) -> None:
        self.wb_state = state
        super().__init__(server_address, _WorkbenchHandler)


class _WorkbenchHandler(BaseHTTPRequestHandler):
    server: WorkbenchHTTPServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        # Keep terminal quiet and crisp unless debugging
        return

    def _allowed_origins(self) -> set[str]:
        port = self.server.server_port
        return {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

    def _verify_api_auth(self) -> bool:
        origin = self.headers.get("Origin")
        if origin and origin not in self._allowed_origins():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin requests are blocked."})
            return False
        token = self.headers.get("X-DiffStory-Token", "")
        if not secrets.compare_digest(token, self.server.wb_state.token):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Missing or invalid DiffStory session token."})
            return False
        return True

    def _read_json_body(self) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length."})
            return None
        if length < 0 or length > _MAX_REQUEST_BYTES:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Request body too large."})
            return None
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Malformed JSON payload."})
            return None
        if not isinstance(parsed, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON payload must be an object."})
            return None
        return parsed

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html_text: str, *, download_name: str | None = None) -> None:
        body = html_text.encode("utf-8")
        self.send_response(int(HTTPStatus.OK))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if download_name:
            safe_name = "".join(c if c.isalnum() or c in "._-" else "-" for c in download_name)
            self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        route = parsed.path

        if route in ("/", "/index.html"):
            state = self.server.wb_state
            with state.lock:
                story = state.latest_story or _empty_welcome_story(state.initial_dir, state.lang)
                cur_repo = str(state.current_repo) if state.current_repo else ""
            gui_ctx: dict[str, object] = {
                "enabled": True,
                "token": state.token,
                "repo_root": cur_repo,
                "port": self.server.server_port,
            }
            self._send_html(render_html(story, gui_context=gui_ctx))
            return

        if not self._verify_api_auth():
            return

        qs = parse_qs(parsed.query)
        state = self.server.wb_state

        if route == "/api/repo-info":
            raw_repo = (qs.get("repo") or [""])[0].strip()
            target = Path(raw_repo).expanduser() if raw_repo else (state.current_repo or state.initial_dir)
            try:
                info = _inspect_repo_info(target, state.state_dir)
            except GitError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "error": str(exc),
                        "recent_repos": _load_recent_repos(state.state_dir),
                    },
                )
                return
            self._send_json(HTTPStatus.OK, info)
            return

        if route == "/api/fs-dirs":
            raw_path = (qs.get("path") or [""])[0].strip() or None
            fallback = state.current_repo.parent if state.current_repo else state.initial_dir
            self._send_json(HTTPStatus.OK, _list_directory_entries(raw_path, fallback))
            return

        if route == "/api/watch-signature":
            raw_repo = (qs.get("repo") or [""])[0].strip()
            target = Path(raw_repo).expanduser() if raw_repo else (state.current_repo or state.initial_dir)
            try:
                sig = _compute_watch_signature(target)
            except GitError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, {"signature": sig})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint."})

    def do_POST(self) -> None:  # noqa: N802
        if not self._verify_api_auth():
            return

        parsed = urlsplit(self.path)
        route = parsed.path
        body = self._read_json_body()
        if body is None:
            return

        state = self.server.wb_state

        if route == "/api/analyze":
            self._handle_analyze(body)
            return

        if route == "/api/export/html":
            with state.lock:
                story = state.latest_story
            if story is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "No analyzed story available to export."})
                return
            # Strictly strip gui_context so downloaded HTML is 100% self-contained offline
            offline_html = render_html(story, gui_context=None)
            self._send_html(offline_html, download_name=f"{story.repo_name}-diffstory.html")
            return

        if route == "/api/save-config":
            self._handle_save_config(body)
            return

        if route == "/api/test-llm":
            self._handle_test_llm(body)
            return

        if route == "/api/post-pr-comment":
            self._handle_post_pr_comment(body)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint."})

    def _handle_analyze(self, body: dict[str, Any]) -> None:
        state = self.server.wb_state
        raw_repo = str(body.get("repo") or "").strip()
        target_repo = Path(raw_repo).expanduser() if raw_repo else (state.current_repo or state.initial_dir)
        mode = str(body.get("mode") or "auto").strip().lower()
        lang = str(body.get("lang") or state.lang or "en").strip().lower()
        if lang not in ("en", "zh"):
            lang = "en"

        diff_spec: str | None = None
        commit: str | None = None
        staged = False
        unstaged = False
        pr_number: int | None = None

        if mode == "staged":
            staged = True
        elif mode == "unstaged":
            unstaged = True
        elif mode == "commit":
            commit = str(body.get("commit") or "HEAD").strip() or "HEAD"
        elif mode == "branch":
            base = str(body.get("base_ref") or "").strip()
            head = str(body.get("head_ref") or "HEAD").strip() or "HEAD"
            if not base:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Base branch is required for branch comparison."})
                return
            diff_spec = f"{base}..{head}"
        elif mode == "range":
            spec = str(body.get("diff_spec") or "").strip()
            if not spec:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Diff range cannot be empty."})
                return
            diff_spec = spec
        elif mode == "pr":
            raw_pr = body.get("pr_number")
            try:
                pr_number = int(str(raw_pr).strip().lstrip("#"))
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "PR number must be an integer."})
                return

        try:
            git = GitRunner(target_repo)
            base_cfg = load_config(git.repo_root, lang=lang)
        except (GitError, ConfigError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        # Apply transient GUI overrides (LLM, risk rules, ignore patterns)
        if "llm_enabled" in body:
            base_cfg.llm.enabled = bool(body.get("llm_enabled"))
        if body.get("provider"):
            base_cfg.llm.provider = str(body["provider"]).strip().lower()
        if body.get("model"):
            base_cfg.llm.model = str(body["model"]).strip()
        if "base_url" in body and body["base_url"] is not None:
            base_cfg.llm.base_url = str(body["base_url"]).strip()
        if body.get("api_key"):
            base_cfg.llm.api_key = str(body["api_key"]).strip()
        if isinstance(body.get("ignore_patterns"), list):
            base_cfg.ignore_patterns = [str(p).strip() for p in body["ignore_patterns"] if str(p).strip()]
        if isinstance(body.get("risk_rules"), dict):
            try:
                base_cfg.risk_rules = RiskRulesConfig.model_validate(body["risk_rules"])
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid risk rules: {exc}"})
                return

        try:
            _, story = run_pipeline(
                git.repo_root,
                diff_spec=diff_spec,
                commit=commit,
                staged=staged,
                unstaged=unstaged,
                pr_number=pr_number,
                config=base_cfg,
            )
        except (GitError, ConfigError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        with state.lock:
            state.current_repo = git.repo_root
            state.lang = story.lang
            state.latest_story = story
        _record_recent_repo(state.state_dir, git.repo_root)

        story_payload = story.model_dump(mode="json")
        story_payload["pr_markdown"] = render_markdown(story)
        repo_info = _inspect_repo_info(git.repo_root, state.state_dir)
        self._send_json(HTTPStatus.OK, {"story": story_payload, "repo_info": repo_info})

    def _handle_save_config(self, body: dict[str, Any]) -> None:
        state = self.server.wb_state
        raw_repo = str(body.get("repo") or "").strip()
        target_repo = Path(raw_repo).expanduser() if raw_repo else (state.current_repo or state.initial_dir)
        try:
            git = GitRunner(target_repo)
        except GitError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        lang = str(body.get("lang") or "en").strip().lower()
        if lang not in ("en", "zh"):
            lang = "en"
        base_branch = str(body.get("base_branch") or "main").strip() or "main"
        ignore_patterns = [
            str(p).strip() for p in (body.get("ignore_patterns") or []) if str(p).strip()
        ]
        try:
            rules = RiskRulesConfig.model_validate(body.get("risk_rules") or {})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid risk rules: {exc}"})
            return

        raw_llm = body.get("llm")
        llm_raw: dict[str, Any] = raw_llm if isinstance(raw_llm, dict) else {}
        # Security: NEVER persist api_key to `.diffstory.yml`!
        yaml_doc: dict[str, Any] = {
            "lang": lang,
            "base_branch": base_branch,
            "ignore_patterns": ignore_patterns,
            "risk_rules": rules.model_dump(),
            "llm": {
                "enabled": bool(llm_raw.get("enabled", False)),
                "provider": str(llm_raw.get("provider") or "openai").strip().lower(),
                "model": str(llm_raw.get("model") or "gpt-4o-mini").strip(),
                "base_url": str(llm_raw.get("base_url") or "").strip(),
            },
        }
        cfg_path = git.repo_root / ".diffstory.yml"
        try:
            cfg_path.write_text(
                yaml.safe_dump(yaml_doc, sort_keys=False, allow_unicode=True),
                encoding="utf-8",
            )
        except OSError as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to write {cfg_path.name}: {exc}"})
            return

        self._send_json(HTTPStatus.OK, {"ok": True, "path": str(cfg_path)})

    def _handle_test_llm(self, body: dict[str, Any]) -> None:
        provider = str(body.get("provider") or "openai").strip().lower()
        model = str(body.get("model") or "").strip()
        base_url = str(body.get("base_url") or "").strip()
        api_key = str(body.get("api_key") or "").strip()

        state = self.server.wb_state
        if not api_key and state.current_repo:
            try:
                resolved = load_config(state.current_repo, provider=provider)
                api_key = resolved.llm.api_key
                if not model:
                    model = resolved.llm.model
                if not base_url:
                    base_url = resolved.llm.base_url
            except ConfigError:
                pass

        llm_cfg = LlmConfig(
            enabled=True,
            provider=provider,
            model=model or "gpt-4o-mini",
            base_url=base_url,
            api_key=api_key,
            timeout_seconds=15.0,
        )
        t0 = time.perf_counter()
        try:
            client = LlmClient(llm_cfg, max_retries=0)
            client.complete(
                [
                    {"role": "system", "content": 'Reply with strict JSON: {"ok": true}'},
                    {"role": "user", "content": "ping"},
                ]
            )
            ms = int((time.perf_counter() - t0) * 1000)
            self._send_json(HTTPStatus.OK, {"ok": True, "latency_ms": ms})
        except LlmProviderError as exc:
            self._send_json(HTTPStatus.OK, {"ok": False, "error": str(exc)})

    def _handle_post_pr_comment(self, body: dict[str, Any]) -> None:
        state = self.server.wb_state
        raw_pr = body.get("pr_number")
        comment_body = str(body.get("body") or "").strip()
        raw_repo = str(body.get("repo") or "").strip()
        target_repo = Path(raw_repo).expanduser() if raw_repo else (state.current_repo or state.initial_dir)

        try:
            pr_num = int(str(raw_pr).strip().lstrip("#"))
            if pr_num <= 0:
                raise ValueError
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Valid positive PR number is required."})
            return

        if not comment_body:
            with state.lock:
                story = state.latest_story
            if story is not None:
                comment_body = render_markdown(story)
        if not comment_body:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Comment body is empty."})
            return

        try:
            git = GitRunner(target_repo)
        except GitError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        try:
            proc = subprocess.run(
                ["gh", "pr", "comment", str(pr_num), "--body-file", "-"],
                cwd=str(git.repo_root),
                input=comment_body,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except FileNotFoundError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "`gh` (GitHub CLI) is not installed. Install GitHub CLI to post PR comments."},
            )
            return

        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip() or f"gh exited with code {proc.returncode}"
            self._send_json(HTTPStatus.OK, {"ok": False, "error": err})
            return

        self._send_json(HTTPStatus.OK, {"ok": True, "url": proc.stdout.strip()})


def create_workbench_server(
    repo_path: str | Path = ".",
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    lang: str = "en",
    state_dir: Path | None = None,
) -> tuple[WorkbenchHTTPServer, str, str]:
    """Instantiate a bound local GUI `WorkbenchHTTPServer` and return `(server, url, token)`."""
    state = WorkbenchState(Path(repo_path), lang=lang, state_dir=state_dir)
    httpd: WorkbenchHTTPServer | None = None
    if port == 0:
        httpd = WorkbenchHTTPServer((host, 0), state)
    else:
        last_err: OSError | None = None
        for cand in range(port, port + 20):
            try:
                httpd = WorkbenchHTTPServer((host, cand), state)
                break
            except OSError as exc:
                last_err = exc
    if httpd is None:
        raise RuntimeError(f"Could not bind local workbench server starting at port {port}: {last_err}")
    actual_port = httpd.server_port
    url = f"http://{host}:{actual_port}"
    return httpd, url, state.token


def serve_workbench(
    repo_path: str | Path = ".",
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    lang: str = "en",
    open_browser: bool = True,
) -> None:
    """Start the interactive local DiffStory GUI server until interrupted (Ctrl+C)."""
    httpd, url, _ = create_workbench_server(repo_path, host=host, port=port, lang=lang)
    is_zh = lang.lower().startswith("zh")
    if is_zh:
        print(f"DiffStory GUI 工作台已启动：{url}（按 Ctrl+C 退出）", flush=True)
    else:
        print(f"DiffStory GUI Workbench running at {url} (press Ctrl+C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
