"""Configuration loading from `.diffstory.yml`, environment variables, and CLI flags."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, ValidationError


class ConfigError(RuntimeError):
    """Raised when `.diffstory.yml` cannot be parsed or fails schema validation."""


class RiskRulesConfig(BaseModel):
    warn_untested_public_api: bool = True
    high_blast_radius_threshold: int = 4
    large_change_lines_threshold: int = 300
    warn_sensitive_patterns: bool = True
    warn_api_routes: bool = True
    warn_env_vars: bool = True
    warn_destructive_migrations: bool = True


class LlmConfig(BaseModel):
    enabled: bool = False
    provider: str = "openai"  # openai | anthropic | ollama | none
    model: str = "gpt-4o-mini"
    base_url: str = ""
    api_key: str = ""
    max_diff_chars: int = 60000
    timeout_seconds: float = 45.0


class DiffStoryConfig(BaseModel):
    lang: str = "en"  # en | zh
    base_branch: str = "main"
    ignore_patterns: list[str] = Field(default_factory=list)
    risk_rules: RiskRulesConfig = Field(default_factory=RiskRulesConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)


def _read_yaml_config(repo_root: Path) -> tuple[dict[str, Any], Path | None]:
    for filename in (".diffstory.yml", ".diffstory.yaml"):
        candidate = repo_root / filename
        if candidate.is_file():
            try:
                raw = yaml.safe_load(candidate.read_text(encoding="utf-8"))
            except yaml.YAMLError as exc:
                raise ConfigError(f"Invalid YAML syntax in {candidate.name}: {exc}") from exc
            if raw is None:
                return {}, candidate
            if not isinstance(raw, dict):
                raise ConfigError(f"Invalid {candidate.name}: top-level value must be a YAML mapping.")
            return raw, candidate
    return {}, None


_DEFAULT_MODEL_BY_PROVIDER: dict[str, str] = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-sonnet-latest",
    "ollama": "qwen2.5-coder:7b",
}


def load_config(
    repo_root: Path,
    *,
    lang: str | None = None,
    no_llm: bool | None = None,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
) -> DiffStoryConfig:
    """Load config with precedence: CLI flags > env vars > .diffstory.yml > defaults.

    Privacy-by-default: LLM is ONLY enabled when explicitly requested via `--llm`,
    `--provider <name>`, `DIFFSTORY_LLM=true`, `DIFFSTORY_PROVIDER=<name>`, or
    `llm.enabled: true` in `.diffstory.yml`. The mere presence of `OPENAI_API_KEY`
    never silently sends private code to external APIs.
    """
    raw, cfg_path = _read_yaml_config(repo_root)
    try:
        cfg = DiffStoryConfig.model_validate(raw)
    except ValidationError as exc:
        src_name = cfg_path.name if cfg_path else ".diffstory.yml"
        raise ConfigError(f"Invalid configuration in {src_name}: {exc}") from exc

    raw_llm = raw.get("llm")
    model_explicit = isinstance(raw_llm, dict) and bool(raw_llm.get("model"))

    # Environment variable defaults
    env_lang = os.environ.get("DIFFSTORY_LANG")
    if env_lang:
        cfg.lang = env_lang.strip().lower()

    env_provider = (os.environ.get("DIFFSTORY_PROVIDER") or "").strip().lower()
    if env_provider:
        cfg.llm.provider = env_provider
        if env_provider != "none":
            cfg.llm.enabled = True

    env_llm = (os.environ.get("DIFFSTORY_LLM") or "").strip().lower()
    if env_llm in ("1", "true", "yes", "on"):
        cfg.llm.enabled = True
    elif env_llm in ("0", "false", "no", "off"):
        cfg.llm.enabled = False

    env_model = os.environ.get("DIFFSTORY_MODEL")
    if env_model:
        cfg.llm.model = env_model.strip()
        model_explicit = True

    # CLI overrides
    if lang:
        cfg.lang = lang.strip().lower()
    if provider:
        cfg.llm.provider = provider.strip().lower()
        cfg.llm.enabled = cfg.llm.provider != "none"
    if model:
        cfg.llm.model = model.strip()
        model_explicit = True
    if base_url:
        cfg.llm.base_url = base_url.strip()

    # Provider-scoped default model & base URL resolution (never leak OPENAI_BASE_URL to Anthropic/Ollama)
    if not model_explicit and cfg.llm.provider in _DEFAULT_MODEL_BY_PROVIDER:
        cfg.llm.model = _DEFAULT_MODEL_BY_PROVIDER[cfg.llm.provider]

    if not cfg.llm.base_url:
        env_base_url = os.environ.get("DIFFSTORY_BASE_URL", "").strip()
        if not env_base_url:
            if cfg.llm.provider == "openai":
                env_base_url = os.environ.get("OPENAI_BASE_URL", "").strip()
            elif cfg.llm.provider == "anthropic":
                env_base_url = os.environ.get("ANTHROPIC_BASE_URL", "").strip()
            elif cfg.llm.provider == "ollama":
                env_base_url = os.environ.get("OLLAMA_HOST", "").strip()
        if env_base_url:
            cfg.llm.base_url = env_base_url

    # Resolve API key based on provider
    if not cfg.llm.api_key:
        if cfg.llm.provider == "anthropic":
            cfg.llm.api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        elif cfg.llm.provider == "openai":
            cfg.llm.api_key = os.environ.get("OPENAI_API_KEY", "")
        elif cfg.llm.provider == "ollama":
            cfg.llm.api_key = os.environ.get("OLLAMA_API_KEY", "")

    # Explicit CLI `--no-llm` / `--llm` always takes final precedence
    if no_llm is True:
        cfg.llm.enabled = False
    elif no_llm is False:
        cfg.llm.enabled = cfg.llm.provider != "none"

    if cfg.lang not in ("en", "zh"):
        cfg.lang = "en"

    return cfg
