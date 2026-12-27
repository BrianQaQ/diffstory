"""Language extractor registry and diff-bundle AST orchestration."""

from __future__ import annotations

from diffstory.ast.base import LanguageExtractor, compute_symbol_changes
from diffstory.ast.python_ast import PythonAstExtractor
from diffstory.ast.structural import (
    CppStructuralExtractor,
    GoStructuralExtractor,
    JavaStructuralExtractor,
    TypeScriptStructuralExtractor,
)
from diffstory.ast.treesitter_backend import TreeSitterExtractor, treesitter_available
from diffstory.git.runner import GitRunner
from diffstory.models import ChangeType, DiffBundle, FileAnalysis, SymbolChange


def get_extractor(language: str | None, *, prefer_treesitter: bool = True) -> LanguageExtractor | None:
    """Resolve the best available extractor for a canonical language identifier."""
    if not language:
        return None
    lang = language.lower()

    # Python's stdlib `ast` is exact and zero-dependency; prefer it for Python.
    if lang == "python":
        return PythonAstExtractor()

    if prefer_treesitter and treesitter_available() and lang in (
        "java",
        "typescript",
        "javascript",
        "cpp",
        "c",
        "go",
    ):
        return TreeSitterExtractor(lang)

    if lang == "java":
        return JavaStructuralExtractor()
    if lang in ("typescript", "javascript"):
        return TypeScriptStructuralExtractor(lang)
    if lang in ("cpp", "c"):
        return CppStructuralExtractor()
    if lang == "go":
        return GoStructuralExtractor()
    return None


def analyze_source(file_path: str, source: str, language: str | None) -> FileAnalysis:
    """Analyze a single source string into a `FileAnalysis`."""
    extractor = get_extractor(language)
    if extractor is None:
        return FileAnalysis(file_path=file_path, language=language, backend="none")
    return extractor.extract(file_path, source)


def analyze_diff_bundle(
    bundle: DiffBundle,
    git_runner: GitRunner | None = None,
) -> tuple[dict[str, FileAnalysis], dict[str, list[SymbolChange]]]:
    """Run BEFORE/AFTER AST analysis for all active files in `bundle`.

    Returns:
        `(after_analyses_by_path, symbol_changes_by_path)`
    """
    analyses: dict[str, FileAnalysis] = {}
    symbol_changes: dict[str, list[SymbolChange]] = {}

    non_binary = [f for f in bundle.active_files if not f.is_binary]
    before_contents: dict[str, str] = {}
    after_contents: dict[str, str] = {}
    if git_runner is not None and non_binary:
        before_paths = [f.old_path or f.path for f in non_binary if f.change_type != ChangeType.ADDED]
        after_paths = [f.path for f in non_binary if f.change_type != ChangeType.DELETED]
        before_contents = git_runner.read_files_batch(bundle.base_ref, before_paths)
        after_contents = git_runner.read_files_batch(bundle.head_ref, after_paths)

    for fdiff in non_binary:
        old_lookup_path = fdiff.old_path or fdiff.path
        before_source = (
            before_contents.get(old_lookup_path) if fdiff.change_type != ChangeType.ADDED else None
        )
        after_source = (
            after_contents.get(fdiff.path) if fdiff.change_type != ChangeType.DELETED else None
        )

        before_analysis = (
            analyze_source(old_lookup_path, before_source, fdiff.language)
            if before_source is not None
            else None
        )
        after_analysis = (
            analyze_source(fdiff.path, after_source, fdiff.language)
            if after_source is not None
            else None
        )

        if after_analysis is not None:
            analyses[fdiff.path] = after_analysis
        elif before_analysis is not None:
            analyses[fdiff.path] = before_analysis

        changes = compute_symbol_changes(fdiff, before_analysis, after_analysis)
        if changes:
            symbol_changes[fdiff.path] = changes

    return analyses, symbol_changes
