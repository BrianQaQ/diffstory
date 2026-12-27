"""Optional LLM narrative generator with strict AST-backed grounding validation."""

from diffstory.narrator.prompt import build_llm_messages
from diffstory.narrator.provider import LlmClient, LlmProviderError
from diffstory.narrator.validator import enhance_story_with_llm, validate_and_apply_narrative

__all__ = [
    "LlmClient",
    "LlmProviderError",
    "build_llm_messages",
    "enhance_story_with_llm",
    "validate_and_apply_narrative",
]
