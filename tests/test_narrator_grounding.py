"""L4 Tests: LLM providers, anti-hallucination grounding validator, and graceful fallbacks."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from diffstory.config import LlmConfig
from diffstory.pipeline import run_pipeline
from tests.conftest import TempGitRepo


def _make_sample_repo(make_git_repo: Callable[[str], TempGitRepo]) -> TempGitRepo:
    repo = make_git_repo("narrator-repo")
    repo.write("src/core.py", "def compute(x: int) -> int:\n    return x + 1\n")
    repo.write("src/api.py", "from src.core import compute\n\ndef handle(x: int) -> int:\n    return compute(x)\n")
    repo.commit_all("init")
    repo.checkout_new("feat/improve")
    repo.write("src/core.py", "def compute(x: int, factor: int = 2) -> int:\n    return x * factor\n")
    repo.write("src/api.py", "from src.core import compute\n\ndef handle(x: int) -> int:\n    return compute(x, 3)\n")
    repo.commit_all("feat: multiply by factor")
    return repo


def test_openai_grounding_strips_hallucinations_and_auto_includes_omitted_files(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    repo = _make_sample_repo(make_git_repo)

    # Deliberately return 1 real file + 1 hallucinated file + 1 hallucinated symbol, and OMIT `src/api.py`
    llm_json = {
        "tldr": "Updated compute multiplier and API handler.",
        "steps": [
            {
                "title": "Update core calculation",
                "summary": "Changes compute to multiply by factor.",
                "why": "Core contract changes first.",
                "category": "breaking",
                "files": ["src/core.py", "src/does_not_exist_hallucination.py"],
                "symbols": ["compute", "FakeNonExistentSymbol"],
                "review_checkpoints": ["Verify default factor value"],
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(llm_json)}}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    from diffstory.config import DiffStoryConfig

    cfg = DiffStoryConfig(
        llm=LlmConfig(enabled=True, provider="openai", model="gpt-4o-mini", api_key="sk-test")
    )
    _, story = run_pipeline(repo.root, diff_spec="main..HEAD", config=cfg, http_client=client)

    assert story.grounding.mode == "llm"
    assert story.grounding.fallback_used is False
    assert story.grounding.dropped_references == 2  # 1 fake file + 1 fake symbol

    all_step_files = [f for s in story.steps for f in s.files]
    assert "src/does_not_exist_hallucination.py" not in all_step_files
    assert "src/core.py" in all_step_files
    # Omitted `src/api.py` must be auto-included so 100% of real changes are covered
    assert "src/api.py" in all_step_files
    assert "FakeNonExistentSymbol" not in story.steps[0].symbols


def test_anthropic_and_ollama_providers_work_with_mock_transport(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    repo = _make_sample_repo(make_git_repo)
    payload = {
        "tldr": "Grounded summary.",
        "steps": [
            {
                "title": "Core and API",
                "summary": "Updates both files.",
                "why": "Small coupled change.",
                "category": "core",
                "files": ["src/core.py", "src/api.py"],
                "symbols": ["compute", "handle"],
                "review_checkpoints": ["Check callers"],
            }
        ],
    }

    # Anthropic
    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/messages")
        return httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(payload)}]})

    from diffstory.config import DiffStoryConfig

    cfg_a = DiffStoryConfig(
        llm=LlmConfig(enabled=True, provider="anthropic", model="claude-3-5-haiku", api_key="ant-key")
    )
    _, story_a = run_pipeline(
        repo.root,
        diff_spec="main..HEAD",
        config=cfg_a,
        http_client=httpx.Client(transport=httpx.MockTransport(anthropic_handler)),
    )
    assert story_a.grounding.mode == "llm"
    assert story_a.grounding.provider == "anthropic"

    # Ollama
    def ollama_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/api/chat")
        return httpx.Response(200, json={"message": {"content": json.dumps(payload)}})

    cfg_o = DiffStoryConfig(
        llm=LlmConfig(enabled=True, provider="ollama", model="qwen2.5-coder:14b")
    )
    _, story_o = run_pipeline(
        repo.root,
        diff_spec="main..HEAD",
        config=cfg_o,
        http_client=httpx.Client(transport=httpx.MockTransport(ollama_handler)),
    )
    assert story_o.grounding.mode == "llm"
    assert story_o.grounding.provider == "ollama"


def test_graceful_fallback_on_http_429_and_malformed_json(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    repo = _make_sample_repo(make_git_repo)
    from diffstory.config import DiffStoryConfig

    # 1. Rate-limit HTTP 429
    def rate_limit_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="Too Many Requests")

    cfg = DiffStoryConfig(
        llm=LlmConfig(enabled=True, provider="openai", model="gpt-4o-mini", api_key="sk-test")
    )
    _, story_429 = run_pipeline(
        repo.root,
        diff_spec="main..HEAD",
        config=cfg,
        http_client=httpx.Client(transport=httpx.MockTransport(rate_limit_handler)),
    )
    assert story_429.grounding.mode == "static"
    assert story_429.grounding.fallback_used is True
    assert "429" in (story_429.grounding.fallback_reason or "")
    assert len(story_429.steps) >= 1

    # 2. Malformed non-JSON output
    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "NOT JSON AT ALL {{"}}]})

    _, story_bad = run_pipeline(
        repo.root,
        diff_spec="main..HEAD",
        config=cfg,
        http_client=httpx.Client(transport=httpx.MockTransport(bad_json_handler)),
    )
    assert story_bad.grounding.mode == "static"
    assert story_bad.grounding.fallback_used is True
    assert len(story_bad.steps) >= 1


def test_config_privacy_default_and_invalid_yaml_error(
    tmp_path: object,
    monkeypatch: object,
) -> None:
    """Verify OPENAI_API_KEY in env NEVER silently enables LLM and invalid YAML raises ConfigError."""
    from pathlib import Path

    import pytest

    from diffstory.config import ConfigError, load_config

    mp = monkeypatch  # type: ignore[assignment]
    assert isinstance(tmp_path, Path)
    mp.setenv("OPENAI_API_KEY", "sk-secret-env-key")  # type: ignore[attr-defined]
    mp.delenv("DIFFSTORY_LLM", raising=False)  # type: ignore[attr-defined]
    mp.delenv("DIFFSTORY_PROVIDER", raising=False)  # type: ignore[attr-defined]

    # Privacy-by-default: must stay offline unless explicitly opted in
    cfg_default = load_config(tmp_path)
    assert cfg_default.llm.enabled is False

    # Explicit opt-in (`--llm`) enables it cleanly
    cfg_optin = load_config(tmp_path, no_llm=False)
    assert cfg_optin.llm.enabled is True

    # Invalid YAML raises clean ConfigError instead of crashing with raw YAML traceback
    (tmp_path / ".diffstory.yml").write_text("llm: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid YAML syntax"):
        load_config(tmp_path)


def test_openai_client_falls_back_on_response_format_400_and_retries_503(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify OpenAI-compatible 400 on `response_format` and transient 503 auto-recover."""
    from diffstory.config import DiffStoryConfig

    repo = _make_sample_repo(make_git_repo)
    payload = {
        "tldr": "Recovered after retries.",
        "steps": [
            {
                "title": "Update core and API",
                "summary": "Updates both files.",
                "why": "Coupled change.",
                "category": "core",
                "files": ["src/core.py", "src/api.py"],
                "symbols": ["compute", "handle"],
                "review_checkpoints": ["Check factor"],
            }
        ],
    }

    calls: list[dict[str, object]] = []

    def resilient_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(503, text="Service Unavailable")
        if "response_format" in body:
            return httpx.Response(400, text="response_format not supported by this model")
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

    cfg = DiffStoryConfig(
        llm=LlmConfig(enabled=True, provider="openai", model="custom-model", base_url="http://mock.local/v1", api_key="k")
    )
    _, story = run_pipeline(
        repo.root,
        diff_spec="main..HEAD",
        config=cfg,
        http_client=httpx.Client(transport=httpx.MockTransport(resilient_handler)),
    )
    assert story.grounding.mode == "llm"
    assert story.grounding.fallback_used is False
    assert len(calls) == 3
    assert "response_format" not in calls[-1]


def test_validator_deduplicates_files_across_steps_and_provider_redacts_url_query(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify LLM cross-step duplicate files are deduplicated and error URLs redact query secrets."""
    from diffstory.config import DiffStoryConfig

    repo = _make_sample_repo(make_git_repo)
    dup_payload = {
        "tldr": "Duplicate step test.",
        "steps": [
            {
                "title": "Step 1",
                "summary": "Core",
                "files": ["src/core.py"],
                "symbols": ["compute"],
            },
            {
                "title": "Step 2",
                "summary": "Core again + API",
                "files": ["src/core.py", "src/api.py"],
                "symbols": ["handle"],
            },
        ],
    }

    def dup_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(dup_payload)}}]})

    cfg = DiffStoryConfig(
        llm=LlmConfig(enabled=True, provider="openai", model="gpt-4o-mini", api_key="sk-test")
    )
    _, story = run_pipeline(
        repo.root,
        diff_spec="main..HEAD",
        config=cfg,
        http_client=httpx.Client(transport=httpx.MockTransport(dup_handler)),
    )
    all_files = [f for st in story.steps for f in st.files]
    assert all_files.count("src/core.py") == 1
    assert "src/api.py" in all_files

    # Network failure on a URL containing `?api_key=TOPSECRET` must redact query string in fallback_reason
    def boom_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    cfg_secret_url = DiffStoryConfig(
        llm=LlmConfig(
            enabled=True,
            provider="openai",
            model="gpt-4o-mini",
            base_url="https://proxy.example.com/v1/chat/completions?api_key=TOPSECRET_QUERY_TOKEN",
            api_key="sk-test",
        )
    )
    _, story_err = run_pipeline(
        repo.root,
        diff_spec="main..HEAD",
        config=cfg_secret_url,
        http_client=httpx.Client(transport=httpx.MockTransport(boom_handler)),
    )
    assert story_err.grounding.fallback_used is True
    assert "TOPSECRET_QUERY_TOKEN" not in (story_err.grounding.fallback_reason or "")
    assert "https://proxy.example.com/v1/chat/completions" in (story_err.grounding.fallback_reason or "")


def test_llm_prompt_allows_single_step_and_includes_external_caller_and_rename_context() -> None:
    """Verify LLM prompt permits 1-step tiny diffs and passes call-site line, external flag, and rename old_path."""
    from diffstory.models import (
        ChangeType,
        DiffBundle,
        FileDiff,
        GraphEdge,
        GraphEdgeKind,
        GraphNode,
        GraphNodeKind,
        ImpactGraph,
        ReviewStory,
    )
    from diffstory.narrator.prompt import build_llm_messages

    bundle = DiffBundle(
        repo_root="/tmp/demo",
        repo_name="demo",
        diff_spec="main..HEAD",
        files=[
            FileDiff(
                path="src/new_api.py",
                old_path="src/old_api.py",
                change_type=ChangeType.RENAMED,
                language="python",
                additions=2,
                deletions=1,
                patch_text="@@ -1 +1 @@\n-def f(): pass\n+def f(x): pass\n",
            )
        ],
    )
    story = ReviewStory(
        repo_name="demo",
        diff_spec="main..HEAD",
        tldr="Rename and update API.",
        graph=ImpactGraph(
            nodes=[
                GraphNode(id="src/new_api.py", label="new_api.py", file_path="src/new_api.py", kind=GraphNodeKind.CORE, is_in_diff=True),
                GraphNode(id="src/ext_caller.py", label="ext_caller.py", file_path="src/ext_caller.py", kind=GraphNodeKind.CALLER, is_in_diff=False),
            ],
            edges=[
                GraphEdge(
                    source="src/ext_caller.py",
                    target="src/new_api.py",
                    kind=GraphEdgeKind.IMPACTS,
                    label="untouched caller of `f` (L19)",
                    line=19,
                )
            ],
        ),
    )
    msgs = build_llm_messages(bundle, story, lang="en")
    assert "1 to 6" in msgs[0]["content"]
    user_payload = json.loads(msgs[1]["content"].split(":\n\n", 1)[1])
    assert user_payload["diff_excerpts"][0]["old_path"] == "src/old_api.py"
    assert user_payload["impact_edges"][0]["line"] == 19
    assert user_payload["impact_edges"][0]["source_is_external"] is True


def test_validator_preserves_dotfiles_and_config_isolates_provider_defaults(
    tmp_path: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `.github/...` dotfiles are not stripped into hallucinated paths and providers get own defaults."""
    from pathlib import Path

    from diffstory.config import load_config
    from diffstory.models import (
        DiffBundle,
        FileDiff,
        GraphNode,
        GraphNodeKind,
        ImpactGraph,
        ReviewStory,
    )
    from diffstory.narrator.validator import validate_and_apply_narrative

    assert isinstance(tmp_path, Path)

    # 1. Dotfiles like `.github/workflows/ci.yml` must remain grounded (NOT corrupted by `lstrip("./")`)
    dot_path = ".github/workflows/ci.yml"
    bundle = DiffBundle(
        repo_root=str(tmp_path),
        repo_name="demo",
        diff_spec="main..HEAD",
        files=[FileDiff(path=dot_path, language="yaml", additions=2, patch_text="@@ -1 +1 @@\n+name: CI\n")],
    )
    static_story = ReviewStory(
        repo_name="demo",
        diff_spec="main..HEAD",
        tldr="Update CI.",
        graph=ImpactGraph(
            nodes=[GraphNode(id=dot_path, label="ci.yml", file_path=dot_path, kind=GraphNodeKind.CONFIG)],
            reading_order=[dot_path],
        ),
    )
    llm_raw = json.dumps(
        {
            "tldr": "Updated CI workflow.",
            "steps": [{"title": "CI", "summary": "Update workflow", "files": [dot_path, "./" + dot_path]}],
        }
    )
    grounded = validate_and_apply_narrative(
        llm_raw, bundle, static_story, {}, provider="openai", model="gpt-4o-mini", elapsed_seconds=0.1
    )
    assert grounded.grounding.fallback_used is False
    assert grounded.grounding.dropped_references == 0
    assert grounded.steps[0].files == [dot_path]

    # 2. Provider-specific default model and base_url isolation
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openai-only-proxy.example/v1")
    monkeypatch.delenv("DIFFSTORY_BASE_URL", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("DIFFSTORY_MODEL", raising=False)

    cfg_anth = load_config(tmp_path, provider="anthropic")
    assert cfg_anth.llm.model != "gpt-4o-mini"
    assert "claude" in cfg_anth.llm.model
    assert cfg_anth.llm.base_url == ""

    cfg_ollama = load_config(tmp_path, provider="ollama")
    assert cfg_ollama.llm.model != "gpt-4o-mini"
    assert cfg_ollama.llm.base_url == ""

    cfg_openai = load_config(tmp_path, provider="openai")
    assert cfg_openai.llm.model == "gpt-4o-mini"
    assert cfg_openai.llm.base_url == "https://openai-only-proxy.example/v1"
