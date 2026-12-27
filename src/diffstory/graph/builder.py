"""Impact graph builder linking modified files, symbols, tests, and untouched callers."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from diffstory.ast.structural import _strip_comments_preserve_lines
from diffstory.git.noise import detect_language, is_test_file
from diffstory.git.runner import GitRunner
from diffstory.models import (
    ChangeType,
    DiffBundle,
    FileAnalysis,
    FileDiff,
    GraphEdge,
    GraphEdgeKind,
    GraphNode,
    GraphNodeKind,
    ImpactGraph,
    SymbolChange,
)

_CONFIG_EXTENSIONS = frozenset({".yml", ".yaml", ".json", ".toml", ".xml", ".ini", ".cfg", ".env", ".md", ".txt"})
_GENERIC_SYMBOL_NAMES = frozenset(
    {
        "get",
        "set",
        "run",
        "main",
        "init",
        "__init__",
        "str",
        "__str__",
        "__repr__",
        "close",
        "open",
        "read",
        "write",
        "build",
        "create",
        "parse",
        "format",
        "test",
        "setup",
        "teardown",
        "toString",
        "equals",
        "hashCode",
    }
)


def _node_id(file_path: str) -> str:
    return file_path.replace("\\", "/")


def _short_label(file_path: str) -> str:
    return PurePosixPath(file_path.replace("\\", "/")).name


def _compute_disambiguated_labels(paths: list[str]) -> dict[str, str]:
    """Return shortest unique display labels (e.g. `auth/index.ts` vs `billing/index.ts`)."""
    norm_paths = [p.replace("\\", "/") for p in paths]
    by_basename: dict[str, list[str]] = {}
    for p in norm_paths:
        by_basename.setdefault(PurePosixPath(p).name, []).append(p)

    labels: dict[str, str] = {}
    for base, group in by_basename.items():
        if len(group) == 1:
            labels[group[0]] = base
            continue
        # Incrementally prepend parent segments until all collisions resolve
        for depth in range(2, 6):
            cand = {p: "/".join(PurePosixPath(p).parts[-depth:]) for p in group}
            if len(set(cand.values())) == len(group):
                labels.update(cand)
                break
        else:
            for p in group:
                labels[p] = p
    return labels


def _normalize_stem(file_path: str) -> str:
    orig_stem = PurePosixPath(file_path.replace("\\", "/")).stem
    if len(orig_stem) > 2 and orig_stem.endswith("IT") and orig_stem[-3].islower():
        orig_stem = orig_stem[:-2]
    stem = orig_stem.lower()
    for prefix in ("test_", "spec_"):
        if stem.startswith(prefix):
            stem = stem[len(prefix) :]
    for suffix in ("_test", "_tests", "_spec", ".test", ".spec", "integrationtest", "tests", "test", "spec"):
        if stem.endswith(suffix) and len(stem) > len(suffix):
            stem = stem[: -len(suffix)]
            break
    return stem


_LANG_FAMILY_MAP: dict[str, str] = {
    "python": "python",
    "typescript": "js",
    "javascript": "js",
    "java": "jvm",
    "kotlin": "jvm",
    "cpp": "c",
    "c": "c",
    "go": "go",
    "rust": "rust",
    "csharp": "dotnet",
    "ruby": "ruby",
    "swift": "swift",
}


def _language_family(lang: str | None) -> str | None:
    if not lang:
        return None
    return _LANG_FAMILY_MAP.get(lang.lower(), lang.lower())


def _module_tokens(file_path: str) -> set[str]:
    norm = file_path.replace("\\", "/")
    no_ext = str(PurePosixPath(norm).with_suffix(""))
    parts = [p for p in no_ext.split("/") if p]
    tokens: set[str] = set()
    if not parts:
        return tokens
    tokens.add(parts[-1])
    if len(parts) >= 2:
        tokens.add("/".join(parts[-2:]))
        tokens.add(".".join(parts[-2:]))
    if len(parts) >= 3:
        tokens.add(".".join(parts[-3:]))
    tokens.add(".".join(parts))
    tokens.add(no_ext)
    return tokens


def _import_matches_target(imp: str, source_file: str, target_file: str) -> bool:
    """Check whether an import/include string in `source_file` refers to `target_file`."""
    cleaned = imp.strip().strip('"').strip("'").replace("\\", "/")
    if not cleaned:
        return False

    target_norm = target_file.replace("\\", "/")
    target_no_ext = str(PurePosixPath(target_norm).with_suffix(""))
    target_name = PurePosixPath(target_norm).name
    target_stem = PurePosixPath(target_norm).stem

    # Relative JS/TS import: ./foo or ../bar/baz
    if cleaned.startswith(".") and "/" in cleaned:
        src_parent = PurePosixPath(source_file.replace("\\", "/")).parent
        joined_parts: list[str] = list(src_parent.parts)
        for seg in cleaned.split("/"):
            if seg in ("", "."):
                continue
            if seg == "..":
                if not joined_parts:
                    return False
                joined_parts.pop()
            else:
                joined_parts.append(seg)
        resolved = "/".join(joined_parts)
        resolved_path = PurePosixPath(resolved)
        resolved_no_ext = (
            str(resolved_path.with_suffix(""))
            if resolved_path.suffix.lower() in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx")
            else resolved
        )
        return (
            resolved == target_norm
            or resolved_no_ext == target_no_ext
            or f"{resolved_no_ext}/index" == target_no_ext
        )

    # Relative Python import: `.models`, `..utils`, `..utils.helper`, `.`
    if cleaned.startswith("."):
        dot_count = len(cleaned) - len(cleaned.lstrip("."))
        rest = cleaned[dot_count:]
        src_parts = [p for p in PurePosixPath(source_file.replace("\\", "/")).parent.parts if p != "."]
        up_levels = dot_count - 1
        if up_levels > len(src_parts):
            return False
        base_parts = src_parts[: len(src_parts) - up_levels] if up_levels else list(src_parts)
        rest_parts = [p for p in rest.split(".") if p]
        resolved_parts = base_parts + rest_parts
        if not resolved_parts:
            return target_no_ext == "__init__"
        resolved = "/".join(resolved_parts)
        if resolved == target_no_ext or f"{resolved}/__init__" == target_no_ext:
            return True
        # Also match `from ..pkg.mod import Symbol` where trailing segment is a symbol name
        if len(rest_parts) >= 2:
            parent_resolved = "/".join(resolved_parts[:-1])
            if parent_resolved == target_no_ext or f"{parent_resolved}/__init__" == target_no_ext:
                return True
        return False

    # C/C++ header include match
    if cleaned == target_name or target_norm.endswith("/" + cleaned) or target_norm == cleaned:
        return True

    # Python / Java / Go dotted or slashed module path
    dotted = cleaned.lstrip(".").replace("/", ".")
    target_dotted = target_no_ext.replace("/", ".")
    if dotted == target_dotted:
        return True
    if target_dotted.endswith("." + dotted) and len(dotted) >= 4:
        return True
    if dotted.endswith("." + target_stem) and len(target_stem) >= 4:
        # Verify parent segment also matches when available
        imp_parts = dotted.split(".")
        tgt_parts = target_dotted.split(".")
        if len(imp_parts) >= 2 and len(tgt_parts) >= 2 and imp_parts[-2] == tgt_parts[-2]:
            return True
    # Java wildcard import `com.foo.bar.*`
    if dotted.endswith(".*"):
        pkg = dotted[:-2]
        if target_dotted.startswith(pkg + ".") or f".{pkg}." in f".{target_dotted}":
            return True
    return False


def _initial_node_kind(fdiff: FileDiff) -> GraphNodeKind:
    if fdiff.is_noise:
        return GraphNodeKind.NOISE
    if fdiff.is_test:
        return GraphNodeKind.TEST
    suffix = PurePosixPath(fdiff.path).suffix.lower()
    if suffix in _CONFIG_EXTENSIONS or fdiff.language in ("yaml", "json", "toml", "xml", "markdown"):
        return GraphNodeKind.CONFIG
    name_lower = PurePosixPath(fdiff.path).name.lower()
    if name_lower in ("cli.py", "main.py", "app.py", "index.ts", "index.js", "main.go", "main.cpp", "application.java"):
        return GraphNodeKind.ENTRY
    return GraphNodeKind.CORE


_EDGE_PRIORITY: dict[GraphEdgeKind, int] = {
    GraphEdgeKind.IMPACTS: 5,
    GraphEdgeKind.TESTS: 4,
    GraphEdgeKind.CALLS: 3,
    GraphEdgeKind.INHERITS: 2,
    GraphEdgeKind.IMPORTS: 1,
}


_GENERIC_STEMS = frozenset(
    {
        "index",
        "init",
        "__init__",
        "utils",
        "util",
        "common",
        "types",
        "helpers",
        "helper",
        "main",
        "app",
        "base",
        "core",
        "config",
    }
)


def _strip_comments_for_scan(content: str, lang: str | None) -> str:
    """Strip comments while preserving line counts so call-site line numbers remain exact."""
    if lang == "python":
        return "\n".join(re.sub(r"#.*$", "", line) for line in content.splitlines())
    return _strip_comments_preserve_lines(content)


def _proximity_rank(candidate: str, target_paths: set[str]) -> int:
    """Rank repository files closest to modified modules first so large repos never truncate local callers."""
    cand_parts = PurePosixPath(candidate.replace("\\", "/")).parts
    cand_parent = PurePosixPath(candidate.replace("\\", "/")).parent
    best = 3
    for tp in target_paths:
        t_posix = PurePosixPath(tp.replace("\\", "/"))
        if cand_parent == t_posix.parent:
            return 0
        t_parts = t_posix.parts
        if len(cand_parts) >= 2 and len(t_parts) >= 2 and cand_parts[:2] == t_parts[:2]:
            best = min(best, 1)
        elif cand_parts and t_parts and cand_parts[0] == t_parts[0]:
            best = min(best, 2)
    return best


def _find_external_callers(
    bundle: DiffBundle,
    git_runner: GitRunner | None,
    symbol_changes: dict[str, list[SymbolChange]],
    active_paths: set[str],
    max_scan_files: int = 400,
) -> list[tuple[str, str, str, int]]:
    """Scan untouched repo files (proximity-ranked) to spot callers of breaking/public symbols.

    Strips comments, verifies owning module/class context with word boundaries, and records the
    exact 1-based line number of the matched call site.
    Returns list of `(external_file_path, target_file_path, matched_symbol_name, line_number)`.
    """
    if git_runner is None or not bundle.head_ref:
        return []

    # Map symbol_name -> list of (target_path, required_context_tokens, is_breaking)
    watched_symbols: dict[str, list[tuple[str, set[str], bool]]] = {}
    watched_languages: set[str] = set()
    watched_targets: set[str] = set()
    files_by_path = {f.path: f for f in bundle.active_files}
    for path, changes in symbol_changes.items():
        fdiff = files_by_path.get(path)
        lang = detect_language(path)
        stem = PurePosixPath(path.replace("\\", "/")).stem
        base_tokens = _module_tokens(path)
        # Also include old_path tokens for RENAMED files so untouched callers of the old path are found
        old_tokens: set[str] = set()
        if fdiff is not None and fdiff.old_path:
            old_tokens = _module_tokens(fdiff.old_path)
            old_stem = PurePosixPath(fdiff.old_path.replace("\\", "/")).stem
            if len(old_stem) >= 3 and old_stem.lower() not in _GENERIC_STEMS:
                old_tokens.add(old_stem)
                watched_symbols.setdefault(old_stem, []).append((path, {old_stem}, True))
        for ch in changes:
            if ch.is_breaking or (
                ch.name not in _GENERIC_SYMBOL_NAMES and len(ch.name) >= 5 and ch.visibility.value == "public"
            ):
                ctx_tokens: set[str] = set()
                if len(stem) >= 3 and stem.lower() not in _GENERIC_STEMS:
                    ctx_tokens.add(stem)
                if "." in ch.qualified_name:
                    owner_cls = ch.qualified_name.split(".")[0]
                    if len(owner_cls) >= 3 and owner_cls.lower() not in _GENERIC_STEMS:
                        ctx_tokens.add(owner_cls)
                elif "::" in ch.qualified_name:
                    owner_cls = ch.qualified_name.split("::")[0]
                    if len(owner_cls) >= 3 and owner_cls.lower() not in _GENERIC_STEMS:
                        ctx_tokens.add(owner_cls)
                for tok in base_tokens | old_tokens:
                    if len(tok) >= 4 and tok.lower() not in _GENERIC_STEMS:
                        ctx_tokens.add(tok)
                watched_symbols.setdefault(ch.name, []).append((path, ctx_tokens, ch.is_breaking))
                watched_targets.add(path)
                if lang:
                    watched_languages.add(lang)

    # Also watch renamed files with no symbol changes (e.g. pure rename still breaks external imports)
    for fdiff in bundle.active_files:
        if fdiff.change_type == ChangeType.RENAMED and fdiff.old_path and fdiff.path not in watched_targets:
            old_stem = PurePosixPath(fdiff.old_path.replace("\\", "/")).stem
            lang = detect_language(fdiff.path)
            if len(old_stem) >= 4 and old_stem.lower() not in _GENERIC_STEMS:
                watched_symbols.setdefault(old_stem, []).append((fdiff.path, {old_stem}, True))
                watched_targets.add(fdiff.path)
                if lang:
                    watched_languages.add(lang)

    if not watched_symbols:
        return []

    pattern = re.compile(r"\b(" + "|".join(re.escape(s) for s in watched_symbols) + r")\b")
    # Pre-filter with C-speed `git grep` to avoid scanning/reading irrelevant files in huge repos
    grepped = git_runner.grep_files(bundle.head_ref, list(watched_symbols.keys()))
    candidate_pool = list(grepped) if grepped is not None else git_runner.list_repo_files(bundle.head_ref)
    candidates = [
        p
        for p in candidate_pool
        if p not in active_paths
        and not is_test_file(p)
        and detect_language(p) in watched_languages
    ]
    candidates.sort(key=lambda p: (_proximity_rank(p, watched_targets), p))
    candidates = candidates[:max_scan_files]

    # Single `git cat-file --batch` call instead of N sequential `git show` subprocesses
    batched_contents = git_runner.read_files_batch(bundle.head_ref, candidates, max_bytes=200_000)

    hits: list[tuple[str, str, str, int]] = []
    for ext_path in candidates:
        content = batched_contents.get(ext_path)
        if not content:
            continue
        ext_lang = detect_language(ext_path)
        clean_content = _strip_comments_for_scan(content, ext_lang)
        clean_lines = clean_content.splitlines()
        # Pick the highest-signal call site per target file (breaking > non-import > earliest line)
        best_for_target: dict[str, tuple[tuple[int, int, int], str, int]] = {}
        for match in pattern.finditer(clean_content):
            sym = match.group(1)
            lineno = clean_content.count("\n", 0, match.start()) + 1
            line_text = clean_lines[lineno - 1].lstrip() if lineno - 1 < len(clean_lines) else ""
            is_import_line = line_text.startswith(("import ", "from ", "package ", "#include"))
            for target_path, ctx_tokens, is_breaking in watched_symbols[sym]:
                if ctx_tokens:
                    context_verified = any(
                        re.search(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])", clean_content)
                        is not None
                        for tok in ctx_tokens
                    )
                else:
                    context_verified = len(sym) >= 10
                if not context_verified:
                    continue
                rank = (0 if is_breaking else 1, 1 if is_import_line else 0, lineno)
                existing = best_for_target.get(target_path)
                if existing is None or rank < existing[0]:
                    best_for_target[target_path] = (rank, sym, lineno)

        for target_path, (_, sym, lineno) in best_for_target.items():
            hits.append((ext_path, target_path, sym, lineno))
            if len(hits) >= 12:
                return hits
    return hits


def _merge_parallel_edges(edges: list[GraphEdge]) -> list[GraphEdge]:
    """Collapse multiple parallel edges between the same (source, target) pair by semantic priority."""
    best_by_pair: dict[tuple[str, str], GraphEdge] = {}
    for edge in edges:
        pair = (edge.source, edge.target)
        existing = best_by_pair.get(pair)
        if existing is None or _EDGE_PRIORITY[edge.kind] > _EDGE_PRIORITY[existing.kind]:
            best_by_pair[pair] = edge
    return list(best_by_pair.values())


def build_impact_graph(
    bundle: DiffBundle,
    analyses: dict[str, FileAnalysis],
    symbol_changes: dict[str, list[SymbolChange]],
    git_runner: GitRunner | None = None,
) -> ImpactGraph:
    """Build directed `ImpactGraph` across modified files and untouched impacted callers."""
    nodes_by_id: dict[str, GraphNode] = {}
    active_files = bundle.active_files
    active_paths = {f.path for f in active_files}

    for fdiff in active_files:
        nid = _node_id(fdiff.path)
        nodes_by_id[nid] = GraphNode(
            id=nid,
            label=_short_label(fdiff.path),
            file_path=fdiff.path,
            change_type=fdiff.change_type,
            old_path=fdiff.old_path,
            kind=_initial_node_kind(fdiff),
            language=fdiff.language,
            additions=fdiff.additions,
            deletions=fdiff.deletions,
            symbol_changes=symbol_changes.get(fdiff.path, []),
            is_in_diff=True,
        )

    edges: list[GraphEdge] = []
    seen_edges: set[tuple[str, str, GraphEdgeKind]] = set()

    def add_edge(src: str, dst: str, kind: GraphEdgeKind, label: str = "", line: int | None = None) -> None:
        if src == dst:
            return
        key = (src, dst, kind)
        if key not in seen_edges:
            seen_edges.add(key)
            edges.append(GraphEdge(source=src, target=dst, kind=kind, label=label, line=line))

    # Map changed symbol names -> defining file paths
    symbol_to_files: dict[str, list[str]] = {}
    for path, analysis in analyses.items():
        for sym in analysis.symbols:
            if len(sym.name) >= 4 and sym.name not in _GENERIC_SYMBOL_NAMES:
                symbol_to_files.setdefault(sym.name, []).append(path)
    for path, changes in symbol_changes.items():
        for ch in changes:
            if len(ch.name) >= 4 and ch.name not in _GENERIC_SYMBOL_NAMES:
                symbol_to_files.setdefault(ch.name, []).append(path)

    # 1. Import edges & symbol reference edges among files in the diff
    for fdiff in active_files:
        src_id = _node_id(fdiff.path)
        src_analysis = analyses.get(fdiff.path)
        if src_analysis is None:
            continue

        for imp in src_analysis.imports:
            for target_fdiff in active_files:
                if target_fdiff.path == fdiff.path:
                    continue
                if _import_matches_target(imp, fdiff.path, target_fdiff.path):
                    edge_kind = GraphEdgeKind.TESTS if fdiff.is_test and not target_fdiff.is_test else GraphEdgeKind.IMPORTS
                    add_edge(src_id, _node_id(target_fdiff.path), edge_kind, label=edge_kind.value)

        src_family = _language_family(fdiff.language)
        for ref in src_analysis.references:
            for target_path in symbol_to_files.get(ref, ()):
                if target_path == fdiff.path or target_path not in active_paths:
                    continue
                target_id = _node_id(target_path)
                # Prevent cross-language phantom edges in monorepos (e.g. TS -> Python same-name helper)
                tgt_family = _language_family(nodes_by_id[target_id].language)
                if src_family and tgt_family and src_family != tgt_family:
                    continue
                if fdiff.is_test and nodes_by_id[target_id].kind != GraphNodeKind.TEST:
                    add_edge(src_id, target_id, GraphEdgeKind.TESTS, label=f"tests {ref}")
                else:
                    add_edge(src_id, target_id, GraphEdgeKind.CALLS, label=f"calls {ref}")

    # 2. Stem-based test-to-source pairing (same language family only; never link tests to configs)
    non_test_files = [
        f for f in active_files if not f.is_test and nodes_by_id[_node_id(f.path)].kind != GraphNodeKind.CONFIG
    ]
    for fdiff in active_files:
        if not fdiff.is_test:
            continue
        test_stem = _normalize_stem(fdiff.path)
        if len(test_stem) < 2:
            continue
        test_family = _language_family(fdiff.language)
        for src in non_test_files:
            src_family = _language_family(src.language)
            if test_family and src_family and test_family != src_family:
                continue
            src_stem = _normalize_stem(src.path)
            if src_stem == test_stem:
                add_edge(_node_id(fdiff.path), _node_id(src.path), GraphEdgeKind.TESTS, label="tests")

    # 3. Untouched external callers referencing breaking / public changed symbols
    external_hits = _find_external_callers(bundle, git_runner, symbol_changes, active_paths)
    for ext_path, target_path, sym_name, call_line in external_hits:
        ext_id = _node_id(ext_path)
        if ext_id not in nodes_by_id:
            nodes_by_id[ext_id] = GraphNode(
                id=ext_id,
                label=_short_label(ext_path),
                file_path=ext_path,
                kind=GraphNodeKind.CALLER,
                language=detect_language(ext_path),
                is_in_diff=False,
            )
        add_edge(ext_id, _node_id(target_path), GraphEdgeKind.IMPACTS, label=f"uses {sym_name}", line=call_line)

    merged_edges = _merge_parallel_edges(edges)

    # Refine node kinds: non-test nodes that only depend on other core nodes and have no dependents -> CALLER
    incoming_non_test: dict[str, int] = {nid: 0 for nid in nodes_by_id}
    outgoing_non_test: dict[str, int] = {nid: 0 for nid in nodes_by_id}
    for edge in merged_edges:
        if edge.kind == GraphEdgeKind.TESTS:
            continue
        incoming_non_test[edge.target] = incoming_non_test.get(edge.target, 0) + 1
        outgoing_non_test[edge.source] = outgoing_non_test.get(edge.source, 0) + 1

    for nid, node in nodes_by_id.items():
        if node.kind == GraphNodeKind.CORE and incoming_non_test.get(nid, 0) == 0 and outgoing_non_test.get(nid, 0) > 0:
            node.kind = GraphNodeKind.CALLER

    # Disambiguate colliding basenames (e.g. `auth/index.ts` vs `billing/index.ts`)
    disambiguated = _compute_disambiguated_labels(list(nodes_by_id.keys()))
    for nid, node in nodes_by_id.items():
        if nid in disambiguated:
            node.label = disambiguated[nid]

    return ImpactGraph(
        nodes=list(nodes_by_id.values()),
        edges=merged_edges,
        reading_order=[],
    )
