"""Base protocol for language extractors and exact symbol-level diffing."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections import defaultdict

from diffstory.models import (
    FileAnalysis,
    FileDiff,
    SymbolChange,
    SymbolChangeKind,
    SymbolInfo,
    SymbolKind,
    Visibility,
)


class LanguageExtractor(ABC):
    """Abstract interface for extracting imports, symbols, and references from source code."""

    backend_name: str = "base"

    @abstractmethod
    def extract(self, file_path: str, source: str) -> FileAnalysis:
        """Parse `source` and return structured `FileAnalysis`."""


def _changed_new_lines(file_diff: FileDiff) -> set[int]:
    """Return 1-based line numbers explicitly added in the AFTER file.

    Deletions are tracked accurately via `_changed_old_lines` against `before_symbols`
    so leading context lines at `hunk.new_start` never falsely flag untouched neighbors.
    """
    lines: set[int] = set()
    for hunk in file_diff.hunks:
        for line in hunk.lines:
            if line.kind == "add" and line.new_lineno is not None:
                lines.add(line.new_lineno)
    return lines


def _changed_old_lines(file_diff: FileDiff) -> set[int]:
    lines: set[int] = set()
    for hunk in file_diff.hunks:
        for line in hunk.lines:
            if line.kind == "del" and line.old_lineno is not None:
                lines.add(line.old_lineno)
    return lines


def _symbol_overlaps_lines(symbol: SymbolInfo, changed_lines: set[int]) -> bool:
    return any(symbol.start_line <= lineno <= symbol.end_line for lineno in changed_lines)


def _normalize_sig(sig: str) -> str:
    return " ".join(sig.split())


def _is_public_api(symbol: SymbolInfo, is_test: bool) -> bool:
    if is_test:
        return False
    if symbol.visibility in (Visibility.PRIVATE, Visibility.INTERNAL):
        return False
    return symbol.kind in (
        SymbolKind.FUNCTION,
        SymbolKind.METHOD,
        SymbolKind.CLASS,
        SymbolKind.INTERFACE,
        SymbolKind.STRUCT,
    )


_TS_OPTIONAL_PARAM_RE = re.compile(r"^[A-Za-z_$]\w*\?\s*(?::|$)")


def _is_optional_param(param: str) -> bool:
    """Return True if a parameter has a default value, TS optional `?`, or variadic catch-all."""
    p = " ".join(param.strip().split())
    if not p:
        return True
    if p in ("*", "/"):
        return True
    if p.startswith(("*", "**", "...")):
        return True
    if "=" in p:
        return True
    return bool(_TS_OPTIONAL_PARAM_RE.match(p))


def _param_base_without_default(param: str) -> str:
    """Normalize a parameter excluding its default value and TS optional `?` marker."""
    head = param.split("=", 1)[0].strip()
    head = re.sub(r"^([A-Za-z_$]\w*)\?", r"\1", head)
    return " ".join(head.split())


_TYPE_POSITIONAL_LANGS = frozenset({"java", "cpp", "c", "go", "csharp", "kotlin", "rust"})
_JAVA_PARAM_MODIFIERS = frozenset({"final", "@NonNull", "@Nullable", "@NotNull"})


def _extract_positional_param_type(param: str, language: str) -> str:
    """Extract normalized type signature for positional languages so pure param renames aren't breaking."""
    head = param.split("=", 1)[0].strip()
    tokens = [t for t in head.split() if t not in _JAVA_PARAM_MODIFIERS]
    if not tokens:
        return ""
    if language == "go":
        if len(tokens) >= 2 and tokens[0].isidentifier():
            return " ".join(tokens[1:])
        return " ".join(tokens)
    if language in ("kotlin", "rust"):
        if ":" in head:
            return " ".join(head.split(":", 1)[1].split())
        return " ".join(tokens)
    if len(tokens) >= 2:
        last = tokens[-1]
        if re.match(r"^[A-Za-z_]\w*$", last):
            return " ".join(tokens[:-1])
        m_arr = re.match(r"^[A-Za-z_]\w*(\[.*\])$", last)
        if m_arr:
            return " ".join([*tokens[:-1], m_arr.group(1)])
    return " ".join(tokens)


def _python_param_pair_compatible(before_param: str, after_param: str) -> bool:
    """Allow adding a Python type annotation to an unannotated param, while catching renames/type changes."""
    b_base = _param_base_without_default(before_param)
    a_base = _param_base_without_default(after_param)
    if b_base == a_base:
        return True
    b_name, _, b_type = b_base.partition(":")
    a_name, _, a_type = a_base.partition(":")
    if b_name.strip() != a_name.strip():
        return False
    # Adding type annotation to a previously untyped Python param is 100% runtime-compatible
    return not b_type.strip()


def _python_params_change_is_breaking(before_params: list[str], after_params: list[str]) -> bool:
    """Python-specific parameter compatibility including `*` keyword-only tightening."""
    def split_kwonly(params: list[str]) -> tuple[list[str], list[str]]:
        if "*" in params:
            idx = params.index("*")
            return [p for p in params[:idx] if p != "/"], params[idx + 1 :]
        return [p for p in params if p != "/"], []

    b_pos, b_kw = split_kwonly(before_params)
    a_pos, a_kw = split_kwonly(after_params)

    # Moving an existing positional param past `*` (to keyword-only) breaks positional callers!
    if len(a_pos) < len(b_pos):
        return True

    for bp, ap in zip(b_pos, a_pos, strict=False):
        if bp == ap:
            continue
        if not _python_param_pair_compatible(bp, ap):
            return True
        if _is_optional_param(bp) and not _is_optional_param(ap):
            return True

    if any(not _is_optional_param(p) for p in a_pos[len(b_pos) :]):
        return True

    b_kw_map = {_param_base_without_default(p).split(":")[0].strip(): p for p in b_kw}
    a_kw_map = {_param_base_without_default(p).split(":")[0].strip(): p for p in a_kw}
    for name, bp in b_kw_map.items():
        if name not in a_kw_map:
            return True
        ap = a_kw_map[name]
        if not _python_param_pair_compatible(bp, ap):
            return True
        if _is_optional_param(bp) and not _is_optional_param(ap):
            return True

    return any(not _is_optional_param(ap) for name, ap in a_kw_map.items() if name not in b_kw_map)


def _normalize_go_param_types(params: list[str]) -> list[str]:
    """Back-propagate shared Go parameter types (`a, b int` -> `['int', 'int']`)."""
    resolved: list[str] = [""] * len(params)
    next_type = ""
    for idx in range(len(params) - 1, -1, -1):
        tokens = params[idx].strip().split()
        if not tokens:
            resolved[idx] = ""
            continue
        if len(tokens) >= 2 and tokens[0].isidentifier():
            ptype = " ".join(tokens[1:])
            resolved[idx] = ptype
            next_type = ptype
        elif len(tokens) == 1 and tokens[0].isidentifier() and next_type:
            resolved[idx] = next_type
        else:
            ptype = " ".join(tokens)
            resolved[idx] = ptype
            next_type = ptype
    return resolved


def _params_change_is_breaking(
    before_params: list[str],
    after_params: list[str],
    *,
    language: str | None = None,
) -> bool:
    """Distinguish truly breaking parameter changes from backward-compatible optional additions or renames."""
    if before_params == after_params:
        return False

    lang = (language or "").lower()
    if lang == "python":
        return _python_params_change_is_breaking(before_params, after_params)

    if len(after_params) < len(before_params):
        return True

    go_b_types = _normalize_go_param_types(before_params) if lang == "go" else []
    go_a_types = _normalize_go_param_types(after_params) if lang == "go" else []

    for idx, (b_param, a_param) in enumerate(zip(before_params, after_params, strict=False)):
        if b_param == a_param:
            continue
        if lang == "go":
            b_key = go_b_types[idx]
            a_key = go_a_types[idx]
        elif lang in _TYPE_POSITIONAL_LANGS:
            b_key = _extract_positional_param_type(b_param, lang)
            a_key = _extract_positional_param_type(a_param, lang)
        else:
            b_key = _param_base_without_default(b_param)
            a_key = _param_base_without_default(a_param)
        if b_key != a_key:
            return True
        if _is_optional_param(b_param) and not _is_optional_param(a_param):
            return True

    new_tail = after_params[len(before_params) :]
    return any(not _is_optional_param(p) for p in new_tail)


def _fields_change_is_breaking(before_fields: list[str], after_fields: list[str]) -> bool:
    """Detect breaking dataclass/model field changes (removed, type-changed, or new required field)."""
    if before_fields == after_fields:
        return False

    def parse_field(raw: str) -> tuple[str, str, bool]:
        has_default = "=" in raw
        left = raw.split("=", 1)[0].strip()
        if ":" in left:
            fname, ftype = left.split(":", 1)
            return fname.strip(), " ".join(ftype.split()), has_default
        return left, "", has_default

    before_map = {parse_field(f)[0]: parse_field(f) for f in before_fields}
    after_map = {parse_field(f)[0]: parse_field(f) for f in after_fields}

    # Removed field or incompatible type change or optional -> required
    for fname, (_, b_type, b_opt) in before_map.items():
        if fname not in after_map:
            return True
        _, a_type, a_opt = after_map[fname]
        if b_type != a_type:
            return True
        if b_opt and not a_opt:
            return True

    # Newly added required field without default breaks existing constructors
    return any(not a_opt for fname, (_, _, a_opt) in after_map.items() if fname not in before_map)


def _describe_signature_change(
    before: SymbolInfo,
    after: SymbolInfo,
    *,
    language: str | None = None,
) -> str:
    details: list[str] = []
    if before.params != after.params:
        compat = (
            ""
            if _params_change_is_breaking(before.params, after.params, language=language)
            else " (backward-compatible)"
        )
        details.append(f"params ({', '.join(before.params)}) -> ({', '.join(after.params)}){compat}")
    if (before.return_type or "") != (after.return_type or ""):
        details.append(f"return {before.return_type or 'void'} -> {after.return_type or 'void'}")
    if before.visibility != after.visibility:
        details.append(f"visibility {before.visibility.value} -> {after.visibility.value}")
    if before.decorators != after.decorators:
        details.append(f"decorators [{', '.join(before.decorators)}] -> [{', '.join(after.decorators)}]")
    if before.fields != after.fields:
        details.append(f"fields [{', '.join(before.fields)}] -> [{', '.join(after.fields)}]")
    if not details:
        details.append(f"{before.signature} -> {after.signature}")
    return "; ".join(details)


def compute_symbol_changes(
    file_diff: FileDiff,
    before: FileAnalysis | None,
    after: FileAnalysis | None,
) -> list[SymbolChange]:
    """Compare BEFORE and AFTER `FileAnalysis` against diff hunks to produce `SymbolChange`s."""
    before_symbols = before.symbols if before else []
    after_symbols = after.symbols if after else []

    if not before_symbols and not after_symbols:
        return []

    changed_new = _changed_new_lines(file_diff)
    changed_old = _changed_old_lines(file_diff)

    before_by_qname: dict[str, list[SymbolInfo]] = defaultdict(list)
    after_by_qname: dict[str, list[SymbolInfo]] = defaultdict(list)
    for sym in before_symbols:
        before_by_qname[sym.qualified_name].append(sym)
    for sym in after_symbols:
        after_by_qname[sym.qualified_name].append(sym)

    changes: list[SymbolChange] = []
    all_qnames = list(dict.fromkeys([*before_by_qname.keys(), *after_by_qname.keys()]))

    for qname in all_qnames:
        b_list = list(before_by_qname.get(qname, []))
        a_list = list(after_by_qname.get(qname, []))

        # 1. Pair identical signatures (including decorators & schema fields) first
        unmatched_b: list[SymbolInfo] = []
        matched_pairs: list[tuple[SymbolInfo, SymbolInfo]] = []
        remaining_a = list(a_list)

        for b_sym in b_list:
            b_norm = _normalize_sig(b_sym.signature)
            exact_idx = next(
                (
                    idx
                    for idx, a_sym in enumerate(remaining_a)
                    if _normalize_sig(a_sym.signature) == b_norm
                    and b_sym.decorators == a_sym.decorators
                    and b_sym.fields == a_sym.fields
                ),
                None,
            )
            if exact_idx is not None:
                matched_pairs.append((b_sym, remaining_a.pop(exact_idx)))
            else:
                unmatched_b.append(b_sym)

        # 2. Check matched same-signature pairs for body modifications
        for b_sym, a_sym in matched_pairs:
            if _symbol_overlaps_lines(a_sym, changed_new) or _symbol_overlaps_lines(b_sym, changed_old):
                changes.append(
                    SymbolChange(
                        file_path=file_diff.path,
                        name=a_sym.name,
                        qualified_name=a_sym.qualified_name,
                        kind=a_sym.kind,
                        visibility=a_sym.visibility,
                        change_kind=SymbolChangeKind.MODIFIED,
                        old_signature=b_sym.signature,
                        new_signature=a_sym.signature,
                        start_line=a_sym.start_line,
                        end_line=a_sym.end_line,
                        is_breaking=False,
                        detail="Implementation modified (signature unchanged)",
                    )
                )

        # 3. Pair remaining unmatched same-qualified-name symbols as SIGNATURE_CHANGED
        pair_count = min(len(unmatched_b), len(remaining_a))
        for i in range(pair_count):
            b_sym = unmatched_b[i]
            a_sym = remaining_a[i]
            decorator_removed_or_changed = any(d not in a_sym.decorators for d in b_sym.decorators)
            # Adding a Python return type annotation to a previously unannotated function is runtime-safe
            return_type_breaking = (b_sym.return_type or "") != (a_sym.return_type or "") and not (
                (file_diff.language or "").lower() == "python" and not b_sym.return_type
            )
            is_breaking = _is_public_api(b_sym, file_diff.is_test) and (
                _params_change_is_breaking(b_sym.params, a_sym.params, language=file_diff.language)
                or return_type_breaking
                or (
                    b_sym.visibility == Visibility.PUBLIC
                    and a_sym.visibility in (Visibility.PRIVATE, Visibility.INTERNAL)
                )
                or decorator_removed_or_changed
                or _fields_change_is_breaking(b_sym.fields, a_sym.fields)
            )
            old_sig_display = (
                f"{' '.join(b_sym.decorators)} {b_sym.signature}" if b_sym.decorators != a_sym.decorators and b_sym.decorators else b_sym.signature
            )
            new_sig_display = (
                f"{' '.join(a_sym.decorators)} {a_sym.signature}" if b_sym.decorators != a_sym.decorators and a_sym.decorators else a_sym.signature
            )
            changes.append(
                SymbolChange(
                    file_path=file_diff.path,
                    name=a_sym.name,
                    qualified_name=a_sym.qualified_name,
                    kind=a_sym.kind,
                    visibility=a_sym.visibility,
                    change_kind=SymbolChangeKind.SIGNATURE_CHANGED,
                    old_signature=old_sig_display,
                    new_signature=new_sig_display,
                    start_line=a_sym.start_line,
                    end_line=a_sym.end_line,
                    is_breaking=is_breaking,
                    detail=_describe_signature_change(b_sym, a_sym, language=file_diff.language),
                )
            )

        # 4. Leftover old symbols -> DELETED
        for b_sym in unmatched_b[pair_count:]:
            changes.append(
                SymbolChange(
                    file_path=file_diff.path,
                    name=b_sym.name,
                    qualified_name=b_sym.qualified_name,
                    kind=b_sym.kind,
                    visibility=b_sym.visibility,
                    change_kind=SymbolChangeKind.DELETED,
                    old_signature=b_sym.signature,
                    new_signature=None,
                    start_line=b_sym.start_line,
                    end_line=b_sym.end_line,
                    is_breaking=_is_public_api(b_sym, file_diff.is_test),
                    detail=f"Removed {b_sym.kind.value} `{b_sym.qualified_name}`",
                )
            )

        # 5. Leftover new symbols -> ADDED
        for a_sym in remaining_a[pair_count:]:
            changes.append(
                SymbolChange(
                    file_path=file_diff.path,
                    name=a_sym.name,
                    qualified_name=a_sym.qualified_name,
                    kind=a_sym.kind,
                    visibility=a_sym.visibility,
                    change_kind=SymbolChangeKind.ADDED,
                    old_signature=None,
                    new_signature=a_sym.signature,
                    start_line=a_sym.start_line,
                    end_line=a_sym.end_line,
                    is_breaking=False,
                    detail=f"Added {a_sym.kind.value} `{a_sym.qualified_name}`",
                )
            )

    # Sort deterministically: breaking first, then by start_line
    changes.sort(key=lambda c: (not c.is_breaking, c.start_line, c.qualified_name))
    return changes
