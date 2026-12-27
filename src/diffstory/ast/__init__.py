"""Multi-language AST symbol extraction and breaking-signature diff engine."""

from diffstory.ast.base import LanguageExtractor, compute_symbol_changes
from diffstory.ast.registry import analyze_diff_bundle, analyze_source, get_extractor

__all__ = [
    "LanguageExtractor",
    "analyze_diff_bundle",
    "analyze_source",
    "compute_symbol_changes",
    "get_extractor",
]
