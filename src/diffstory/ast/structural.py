"""Comment/string-aware structural symbol extractor for Java, TypeScript/JS, C++, and Go.

Used as a zero-dependency fallback whenever native `tree-sitter` grammars are not installed.
"""

from __future__ import annotations

import re

from diffstory.ast.base import LanguageExtractor
from diffstory.models import FileAnalysis, SymbolInfo, SymbolKind, Visibility

_CONTROL_KEYWORDS = frozenset(
    {
        "if",
        "else",
        "for",
        "while",
        "switch",
        "catch",
        "synchronized",
        "return",
        "throw",
        "new",
        "case",
        "default",
        "try",
        "do",
        "typeof",
        "sizeof",
        "delete",
        "await",
        "yield",
    }
)

_CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")


def _strip_comments_preserve_lines(source: str) -> str:
    """Replace // and /* */ comments and string contents with spaces while preserving line numbers."""
    out: list[str] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        # Line comment
        if ch == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
            continue
        # Block comment
        if ch == "/" and nxt == "*":
            out.append("  ")
            i += 2
            while i < n:
                if source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    out.append("  ")
                    i += 2
                    break
                out.append("\n" if source[i] == "\n" else " ")
                i += 1
            continue
        # String literal (", ', `)
        if ch in ('"', "'", "`"):
            quote = ch
            out.append(quote)
            i += 1
            while i < n:
                c = source[i]
                if c == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                    continue
                if c == quote:
                    out.append(quote)
                    i += 1
                    break
                out.append("\n" if c == "\n" else " ")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _find_block_end_line(clean_lines: list[str], start_idx: int) -> int:
    """Find 1-based closing brace line for a block starting at 0-based `start_idx`."""
    depth = 0
    seen_open = False
    for idx in range(start_idx, len(clean_lines)):
        line = clean_lines[idx]
        for ch in line:
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth <= 0:
                    return idx + 1
        if not seen_open and ";" in line:
            return idx + 1
    return start_idx + 1


def _split_params(raw_params: str) -> list[str]:
    raw = " ".join(raw_params.strip().split())
    if not raw:
        return []
    params: list[str] = []
    cur: list[str] = []
    angle = paren = bracket = 0
    for ch in raw:
        if ch == "<":
            angle += 1
        elif ch == ">":
            angle = max(0, angle - 1)
        elif ch == "(":
            paren += 1
        elif ch == ")":
            paren = max(0, paren - 1)
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket = max(0, bracket - 1)
        elif ch == "," and angle == 0 and paren == 0 and bracket == 0:
            item = "".join(cur).strip()
            if item:
                params.append(item)
            cur = []
            continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        params.append(tail)
    return params


def _extract_references(clean_source: str) -> list[str]:
    refs = {m.group(1) for m in _CALL_RE.finditer(clean_source) if m.group(1) not in _CONTROL_KEYWORDS}
    return sorted(refs)


def _join_signature_window(clean_lines: list[str], idx: int, max_lines: int = 8) -> str:
    chunk = [clean_lines[idx].strip()]
    for offset in range(1, max_lines):
        if idx + offset >= len(clean_lines):
            break
        cur = " ".join(chunk)
        if "{" in cur or ";" in cur or "=>" in cur:
            break
        nxt = clean_lines[idx + offset].strip()
        if not nxt:
            break
        chunk.append(nxt)
    return " ".join(chunk)


def _strip_leading_java_annotations(text: str) -> str:
    """Strip leading Java annotations (`@Override`, `@Deprecated(since="1")`) while keeping code on the same line."""
    s = text.lstrip()
    while s.startswith("@"):
        i = 1
        n = len(s)
        while i < n and (s[i].isalnum() or s[i] in "._"):
            i += 1
        if i == 1:
            break
        while i < n and s[i].isspace():
            i += 1
        if i < n and s[i] == "(":
            depth = 0
            while i < n:
                if s[i] == "(":
                    depth += 1
                elif s[i] == ")":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
        s = s[i:].lstrip()
    return s


def _extract_balanced_parens(text: str, open_idx: int) -> tuple[str, int] | None:
    """Extract inner content of balanced `(...)` starting at `open_idx`; returns `(inner, end_idx_exclusive)`."""
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "(":
        return None
    depth = 0
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : idx], idx + 1
    return None


def _parse_java_record_fields(params: list[str]) -> list[str]:
    fields: list[str] = []
    for raw in params:
        cleaned = _strip_leading_java_annotations(raw)
        cleaned = re.sub(r"\bfinal\b\s*", "", cleaned).strip()
        tokens = cleaned.rsplit(None, 1)
        if len(tokens) == 2:
            fields.append(f"{tokens[1].strip()}: {tokens[0].strip()}")
    return fields


class JavaStructuralExtractor(LanguageExtractor):
    backend_name = "structural-java"

    _IMPORT_RE = re.compile(r"^\s*import\s+(?:static\s+)?([\w.*]+)\s*;")
    _TYPE_RE = re.compile(
        r"^\s*(?:(public|protected|private)\s+)?(?:(?:abstract|final|static|sealed|non-sealed)\s+)*"
        r"(class|interface|enum|record)\s+([A-Za-z_]\w*)(?:\s*<[^>]+>)?"
    )
    _METHOD_RE = re.compile(
        r"^\s*(?:(public|protected|private)\s+)?"
        r"(?:(?:static|final|abstract|synchronized|default|native|strictfp)\s+)*"
        r"(?:<[^>]+>\s+)?"
        r"(?:(?P<ret>[\w\[\]<>?.,\s]+?)\s+)?"
        r"(?P<name>[A-Za-z_]\w*)\s*\((?P<params>[^)]*)\)\s*"
        r"(?:throws\s+[\w.,\s]+)?\s*(?:\{|;)"
    )

    def extract(self, file_path: str, source: str) -> FileAnalysis:
        clean = _strip_comments_preserve_lines(source)
        clean_lines = clean.splitlines()
        raw_lines = source.splitlines()

        imports: list[str] = []
        symbols: list[SymbolInfo] = []
        type_scopes: list[tuple[str, int, int]] = []  # (type_name, end_line, member_brace_depth)
        brace_depth = 0

        for idx, raw_line in enumerate(raw_lines):
            lineno = idx + 1
            cur_depth = brace_depth
            clean_line = clean_lines[idx]
            brace_depth = max(0, brace_depth + clean_line.count("{") - clean_line.count("}"))

            while type_scopes and lineno > type_scopes[-1][1]:
                type_scopes.pop()

            m_imp = self._IMPORT_RE.match(raw_line)
            if m_imp:
                imports.append(m_imp.group(1))
                continue

            stripped = _strip_leading_java_annotations(clean_line.strip())
            if not stripped or stripped.startswith("package "):
                continue

            window = _strip_leading_java_annotations(_join_signature_window(clean_lines, idx))
            m_type = self._TYPE_RE.match(window)
            if m_type and (not type_scopes or cur_depth == type_scopes[-1][2]):
                vis_str, kind_str, name = m_type.group(1), m_type.group(2), m_type.group(3)
                vis = Visibility(vis_str) if vis_str else Visibility.INTERNAL
                kind_map = {
                    "class": SymbolKind.CLASS,
                    "record": SymbolKind.CLASS,
                    "interface": SymbolKind.INTERFACE,
                    "enum": SymbolKind.ENUM,
                }
                end_line = _find_block_end_line(clean_lines, idx)
                qname = ".".join([*[t[0] for t in type_scopes], name])
                rec_params: list[str] = []
                rec_fields: list[str] = []
                sig = f"{vis_str + ' ' if vis_str else ''}{kind_str} {name}"
                if kind_str == "record":
                    after_name = window[m_type.end() :].lstrip()
                    if after_name.startswith("("):
                        parsed_rec = _extract_balanced_parens(after_name, 0)
                        if parsed_rec is not None:
                            rec_params = _split_params(parsed_rec[0])
                            rec_fields = _parse_java_record_fields(rec_params)
                            sig = f"{sig}({', '.join(rec_params)})"
                symbols.append(
                    SymbolInfo(
                        name=name,
                        qualified_name=qname,
                        kind=kind_map[kind_str],
                        visibility=vis,
                        signature=sig,
                        params=rec_params,
                        return_type=None,
                        fields=rec_fields,
                        start_line=lineno,
                        end_line=end_line,
                        file_path=file_path,
                    )
                )
                type_scopes.append((name, end_line, cur_depth + 1))
                continue

            # Only scan method/constructor declarations directly at class member brace depth
            if not type_scopes or cur_depth != type_scopes[-1][2]:
                continue

            m_method = self._METHOD_RE.match(window)
            if m_method:
                name = m_method.group("name")
                if name in _CONTROL_KEYWORDS:
                    continue
                ret_raw = (m_method.group("ret") or "").strip()
                ret_tokens = ret_raw.split()
                # Avoid matching field initializations or statements like `throw new ...` / `return foo(...)`
                if "=" in ret_raw or any(tok in _CONTROL_KEYWORDS or tok == "assert" for tok in ret_tokens):
                    continue
                # A real Java method must have a return type OR be a constructor matching enclosing class name
                enclosing_type = type_scopes[-1][0]
                if not ret_raw and name != enclosing_type:
                    continue
                vis_str = m_method.group(1)
                vis = Visibility(vis_str) if vis_str else Visibility.INTERNAL
                params = _split_params(m_method.group("params"))
                end_line = _find_block_end_line(clean_lines, idx)
                owner = ".".join(t[0] for t in type_scopes)
                qname = f"{owner}.{name}"
                ret = ret_raw if ret_raw else None
                sig_prefix = f"{vis_str} " if vis_str else ""
                sig_ret = f"{ret} " if ret else ""
                symbols.append(
                    SymbolInfo(
                        name=name,
                        qualified_name=qname,
                        kind=SymbolKind.METHOD,
                        visibility=vis,
                        signature=f"{sig_prefix}{sig_ret}{name}({', '.join(params)})",
                        params=params,
                        return_type=ret,
                        start_line=lineno,
                        end_line=end_line,
                        file_path=file_path,
                    )
                )

        return FileAnalysis(
            file_path=file_path,
            language="java",
            backend=self.backend_name,
            imports=list(dict.fromkeys(imports)),
            symbols=symbols,
            references=_extract_references(clean),
        )


class TypeScriptStructuralExtractor(LanguageExtractor):
    backend_name = "structural-ts"

    _IMPORT_RE = re.compile(r"""(?:from\s+|import\s+|require\s*\(\s*)['"]([^'"]+)['"]""")
    _TYPE_RE = re.compile(
        r"^\s*(?:(export)\s+)?(?:default\s+)?(?:abstract\s+)?(class|interface|enum)\s+([A-Za-z_$]\w*)"
    )
    _TYPE_ALIAS_RE = re.compile(
        r"^\s*(?:(export)\s+)?type\s+([A-Za-z_$]\w*)(?:\s*<[^>]+>)?\s*=\s*(.+)"
    )
    _FUNC_HEAD_RE = re.compile(
        r"^\s*(?:(export)\s+)?(?:default\s+)?(?:(async)\s+)?function\s+([A-Za-z_$]\w*)\s*"
        r"(?:<[^>]+>)?\s*(?=\()"
    )
    _ARROW_HEAD_RE = re.compile(
        r"^\s*(?:(export)\s+)?(?:const|let|var)\s+([A-Za-z_$]\w*)\s*=\s*(?:(async)\s+)?"
        r"(?:<[^>]+>)?\s*(?=\()"
    )
    _METHOD_HEAD_RE = re.compile(
        r"^\s*(?:(public|protected|private)\s+)?"
        r"(?:(?:static|readonly|override|get|set)\s+)*"
        r"(?:(abstract)\s+)?"
        r"(?:(?:static|readonly|override)\s+)*"
        r"(?:(async)\s+)?"
        r"([A-Za-z_$]\w*)\s*(?:<[^>]+>)?\s*(?=\()"
    )

    @classmethod
    def _parse_ts_func(cls, window: str) -> tuple[str | None, str | None, str, list[str], str | None] | None:
        m = cls._FUNC_HEAD_RE.match(window)
        if not m:
            return None
        exported, is_async, name = m.groups()
        parsed = _extract_balanced_parens(window, m.end())
        if parsed is None:
            return None
        raw_p, after_p = parsed
        rest = window[after_p:].lstrip()
        brace_idx = rest.find("{")
        if brace_idx == -1:
            return None
        ret_seg = rest[:brace_idx].strip()
        ret = ret_seg[1:].strip() if ret_seg.startswith(":") else None
        return exported, is_async, name, _split_params(raw_p), ret or None

    @classmethod
    def _parse_ts_arrow(cls, window: str) -> tuple[str | None, str, str | None, list[str], str | None] | None:
        m = cls._ARROW_HEAD_RE.match(window)
        if not m:
            return None
        exported, name, is_async = m.groups()
        parsed = _extract_balanced_parens(window, m.end())
        if parsed is None:
            return None
        raw_p, after_p = parsed
        rest = window[after_p:].lstrip()
        arrow_idx = rest.find("=>")
        if arrow_idx == -1:
            return None
        ret_seg = rest[:arrow_idx].strip()
        ret = ret_seg[1:].strip() if ret_seg.startswith(":") else None
        return exported, name, is_async, _split_params(raw_p), ret or None

    @classmethod
    def _parse_ts_method(
        cls, window: str, *, allow_semicolon: bool
    ) -> tuple[str | None, bool, str | None, str, list[str], str | None] | None:
        m = cls._METHOD_HEAD_RE.match(window)
        if not m:
            return None
        vis_str, abstract_kw, is_async, name = m.groups()
        if name in _CONTROL_KEYWORDS:
            return None
        parsed = _extract_balanced_parens(window, m.end())
        if parsed is None:
            return None
        raw_p, after_p = parsed
        rest = window[after_p:].lstrip()
        is_abstract = bool(abstract_kw)
        brace_idx = rest.find("{")
        semi_idx = rest.find(";")
        if brace_idx != -1 and (semi_idx == -1 or brace_idx < semi_idx):
            term_idx = brace_idx
        elif (allow_semicolon or is_abstract) and semi_idx != -1:
            term_idx = semi_idx
        else:
            return None
        ret_seg = rest[:term_idx].strip()
        if ret_seg and not ret_seg.startswith(":"):
            return None
        ret = ret_seg[1:].strip() if ret_seg.startswith(":") else None
        return vis_str, is_abstract, is_async, name, _split_params(raw_p), ret or None

    def __init__(self, language: str = "typescript") -> None:
        self.language = language

    def extract(self, file_path: str, source: str) -> FileAnalysis:
        clean = _strip_comments_preserve_lines(source)
        clean_lines = clean.splitlines()
        raw_lines = source.splitlines()

        imports: list[str] = []
        symbols: list[SymbolInfo] = []
        type_scopes: list[tuple[str, int, int, str]] = []  # (type_name, end_line, member_depth, kind_str)
        brace_depth = 0

        for idx, raw_line in enumerate(raw_lines):
            lineno = idx + 1
            cur_depth = brace_depth
            clean_line = clean_lines[idx]
            brace_depth = max(0, brace_depth + clean_line.count("{") - clean_line.count("}"))

            while type_scopes and lineno > type_scopes[-1][1]:
                type_scopes.pop()

            for m_imp in self._IMPORT_RE.finditer(raw_line):
                imports.append(m_imp.group(1))

            stripped = clean_line.strip()
            if not stripped:
                continue
            window = _join_signature_window(clean_lines, idx)

            m_type = self._TYPE_RE.match(window)
            if m_type and cur_depth == 0:
                exported, kind_str, name = m_type.group(1), m_type.group(2), m_type.group(3)
                vis = Visibility.PUBLIC if exported else Visibility.INTERNAL
                kind_map = {
                    "class": SymbolKind.CLASS,
                    "interface": SymbolKind.INTERFACE,
                    "enum": SymbolKind.ENUM,
                }
                end_line = _find_block_end_line(clean_lines, idx)
                symbols.append(
                    SymbolInfo(
                        name=name,
                        qualified_name=name,
                        kind=kind_map[kind_str],
                        visibility=vis,
                        signature=f"{'export ' if exported else ''}{kind_str} {name}",
                        params=[],
                        return_type=None,
                        start_line=lineno,
                        end_line=end_line,
                        file_path=file_path,
                    )
                )
                type_scopes.append((name, end_line, cur_depth + 1, kind_str))
                continue

            if cur_depth == 0:
                m_alias = self._TYPE_ALIAS_RE.match(window)
                if m_alias:
                    exported, name, rhs = m_alias.groups()
                    vis = Visibility.PUBLIC if exported else Visibility.INTERNAL
                    end_line = _find_block_end_line(clean_lines, idx)
                    compact_rhs = " ".join(rhs.strip().rstrip(";").split())[:100]
                    symbols.append(
                        SymbolInfo(
                            name=name,
                            qualified_name=name,
                            kind=SymbolKind.INTERFACE,
                            visibility=vis,
                            signature=f"{'export ' if exported else ''}type {name} = {compact_rhs}",
                            params=[],
                            return_type=compact_rhs,
                            start_line=lineno,
                            end_line=end_line,
                            file_path=file_path,
                        )
                    )
                    continue
                parsed_fn = self._parse_ts_func(window)
                if parsed_fn is not None:
                    exported, is_async, name, params, ret = parsed_fn
                    end_line = _find_block_end_line(clean_lines, idx)
                    vis = Visibility.PUBLIC if exported else Visibility.INTERNAL
                    prefix = f"{'export ' if exported else ''}{'async ' if is_async else ''}function "
                    sig = f"{prefix}{name}({', '.join(params)}){': ' + ret if ret else ''}"
                    symbols.append(
                        SymbolInfo(
                            name=name,
                            qualified_name=name,
                            kind=SymbolKind.FUNCTION,
                            visibility=vis,
                            signature=sig,
                            params=params,
                            return_type=ret,
                            start_line=lineno,
                            end_line=end_line,
                            file_path=file_path,
                        )
                    )
                    continue

                parsed_arr = self._parse_ts_arrow(window)
                if parsed_arr is not None:
                    exported, name, is_async, params, ret = parsed_arr
                    end_line = _find_block_end_line(clean_lines, idx)
                    vis = Visibility.PUBLIC if exported else Visibility.INTERNAL
                    sig = f"{'export ' if exported else ''}const {name} = {'async ' if is_async else ''}({', '.join(params)}){': ' + ret if ret else ''} =>"
                    symbols.append(
                        SymbolInfo(
                            name=name,
                            qualified_name=name,
                            kind=SymbolKind.FUNCTION,
                            visibility=vis,
                            signature=sig,
                            params=params,
                            return_type=ret,
                            start_line=lineno,
                            end_line=end_line,
                            file_path=file_path,
                        )
                    )
                    continue

            if type_scopes and cur_depth == type_scopes[-1][2]:
                scope_kind = type_scopes[-1][3]
                parsed_m = self._parse_ts_method(window, allow_semicolon=(scope_kind == "interface"))
                if parsed_m is not None:
                    vis_str, is_abstract, is_async, name, params, ret = parsed_m
                    end_line = _find_block_end_line(clean_lines, idx)
                    vis = Visibility(vis_str) if vis_str else Visibility.PUBLIC
                    owner = type_scopes[-1][0]
                    abs_prefix = "abstract " if is_abstract else ""
                    sig = f"{abs_prefix}{'async ' if is_async else ''}{name}({', '.join(params)}){': ' + ret if ret else ''}"
                    symbols.append(
                        SymbolInfo(
                            name=name,
                            qualified_name=f"{owner}.{name}",
                            kind=SymbolKind.METHOD,
                            visibility=vis,
                            signature=sig,
                            params=params,
                            return_type=ret,
                            start_line=lineno,
                            end_line=end_line,
                            file_path=file_path,
                        )
                    )

        return FileAnalysis(
            file_path=file_path,
            language=self.language,
            backend=self.backend_name,
            imports=list(dict.fromkeys(imports)),
            symbols=symbols,
            references=_extract_references(clean),
        )


class CppStructuralExtractor(LanguageExtractor):
    backend_name = "structural-cpp"

    _INCLUDE_RE = re.compile(r'^\s*#include\s+[<"]([^>"]+)[>"]')
    _TYPE_RE = re.compile(r"^\s*(?:template\s*<[^>]+>\s*)?(class|struct|enum\s+class|enum|namespace)\s+([A-Za-z_]\w*)")
    _LEAD_MOD_RE = re.compile(r"^(?:(?:template\s*<[^>]+>|static|inline|virtual|constexpr|explicit|extern)\s+)+")
    _CTOR_NAME_RE = re.compile(r"^(?P<name>(?:[A-Za-z_]\w*::)*~?[A-Za-z_]\w*)$")
    _RET_NAME_RE = re.compile(
        r"^(?P<ret>[A-Za-z_][\w:<>*&\s]*?)(?:\s+|(?=[*&]))(?P<ptrs>[*&\s]*)(?P<name>(?:[A-Za-z_]\w*::)*~?[A-Za-z_]\w*)$"
    )
    _SUFFIX_RE = re.compile(
        r"^(?:const\b\s*|volatile\b\s*|noexcept(?:\([^)]*\))?\s*|override\b\s*|final\b\s*|->\s*[\w:<>*&\s]+\s*)*"
        r"(?:=\s*(?:0|default|delete)\s*)?"
        r"(?::[^{;]+?)?"
        r"(?:\{|;)"
    )

    @classmethod
    def _parse_cpp_func(
        cls, window: str, enclosing_type: str | None
    ) -> tuple[str | None, str, list[str]] | None:
        s = cls._LEAD_MOD_RE.sub("", window.strip()).strip()
        paren_idx = s.find("(")
        if paren_idx <= 0:
            return None
        prefix = s[:paren_idx].strip()
        if "=" in prefix:
            return None
        parsed = _extract_balanced_parens(s, paren_idx)
        if parsed is None:
            return None
        raw_p, after_p = parsed
        rest = s[after_p:].lstrip()
        if not cls._SUFFIX_RE.match(rest):
            return None

        # Constructor / destructor without return type
        m_ctor = cls._CTOR_NAME_RE.match(prefix)
        if m_ctor:
            name_raw = m_ctor.group("name")
            parts = name_raw.split("::")
            short_name = parts[-1]
            if short_name in _CONTROL_KEYWORDS:
                return None
            is_dtor = short_name.startswith("~")
            is_inline_ctor = enclosing_type is not None and short_name.lstrip("~") == enclosing_type
            is_out_of_line_ctor = len(parts) >= 2 and parts[-1].lstrip("~") == parts[-2]
            if is_dtor or is_inline_ctor or is_out_of_line_ctor:
                return None, name_raw, _split_params(raw_p)
            return None

        m_ret = cls._RET_NAME_RE.match(prefix)
        if not m_ret:
            return None
        name_raw = m_ret.group("name")
        short_name = name_raw.split("::")[-1]
        if short_name in _CONTROL_KEYWORDS:
            return None
        ret_raw = (m_ret.group("ret") + " " + m_ret.group("ptrs")).strip()
        ret = " ".join(ret_raw.split())
        if any(tok in _CONTROL_KEYWORDS for tok in ret.split()):
            return None
        return ret, name_raw, _split_params(raw_p)

    def extract(self, file_path: str, source: str) -> FileAnalysis:
        clean = _strip_comments_preserve_lines(source)
        clean_lines = clean.splitlines()
        raw_lines = source.splitlines()

        imports: list[str] = []
        symbols: list[SymbolInfo] = []
        scopes: list[tuple[str, int, Visibility, int]] = []  # (name, end_line, visibility, member_depth)
        brace_depth = 0

        for idx, raw_line in enumerate(raw_lines):
            lineno = idx + 1
            cur_depth = brace_depth
            clean_line = clean_lines[idx]
            brace_depth = max(0, brace_depth + clean_line.count("{") - clean_line.count("}"))

            while scopes and lineno > scopes[-1][1]:
                scopes.pop()

            m_inc = self._INCLUDE_RE.match(raw_line)
            if m_inc:
                imports.append(m_inc.group(1))
                continue

            stripped = clean_line.strip()
            if not stripped or stripped.startswith("#"):
                continue

            expected_depth = scopes[-1][3] if scopes else 0
            if scopes and cur_depth == expected_depth and stripped in ("public:", "protected:", "private:"):
                name_s, end_s, _, depth_s = scopes[-1]
                scopes[-1] = (name_s, end_s, Visibility(stripped[:-1]), depth_s)
                continue

            if cur_depth != expected_depth:
                continue

            window = _join_signature_window(clean_lines, idx)
            m_type = self._TYPE_RE.match(window)
            if m_type and "{" in window:
                kind_raw, name = m_type.group(1), m_type.group(2)
                kind_key = kind_raw.split()[0]
                kind_map = {
                    "class": SymbolKind.CLASS,
                    "struct": SymbolKind.STRUCT,
                    "enum": SymbolKind.ENUM,
                    "namespace": SymbolKind.NAMESPACE,
                }
                end_line = _find_block_end_line(clean_lines, idx)
                default_vis = Visibility.PRIVATE if kind_key == "class" else Visibility.PUBLIC
                prefix = "::".join(s[0] for s in scopes)
                qname = f"{prefix}::{name}" if prefix else name
                symbols.append(
                    SymbolInfo(
                        name=name,
                        qualified_name=qname,
                        kind=kind_map[kind_key],
                        visibility=Visibility.PUBLIC,
                        signature=f"{kind_raw} {name}",
                        params=[],
                        return_type=None,
                        start_line=lineno,
                        end_line=end_line,
                        file_path=file_path,
                    )
                )
                scopes.append((name, end_line, default_vis, cur_depth + 1))
                continue

            enclosing_type = scopes[-1][0] if scopes else None
            parsed_cpp = self._parse_cpp_func(window, enclosing_type)
            if parsed_cpp is not None:
                ret, name_raw, params = parsed_cpp
                short_name = name_raw.split("::")[-1]
                end_line = _find_block_end_line(clean_lines, idx)
                cur_vis = scopes[-1][2] if scopes else Visibility.PUBLIC
                if "::" in name_raw:
                    qname = name_raw
                    kind = SymbolKind.METHOD
                elif scopes:
                    qname = "::".join([*[s[0] for s in scopes], short_name])
                    kind = SymbolKind.METHOD
                else:
                    qname = short_name
                    kind = SymbolKind.FUNCTION
                sig_prefix = f"{ret} " if ret else ""
                symbols.append(
                    SymbolInfo(
                        name=short_name,
                        qualified_name=qname,
                        kind=kind,
                        visibility=cur_vis,
                        signature=f"{sig_prefix}{name_raw}({', '.join(params)})",
                        params=params,
                        return_type=ret,
                        start_line=lineno,
                        end_line=end_line,
                        file_path=file_path,
                    )
                )

        return FileAnalysis(
            file_path=file_path,
            language="cpp",
            backend=self.backend_name,
            imports=list(dict.fromkeys(imports)),
            symbols=symbols,
            references=_extract_references(clean),
        )


class GoStructuralExtractor(LanguageExtractor):
    backend_name = "structural-go"

    _IMPORT_LINE_RE = re.compile(r'^\s*(?:[\w.]+\s+)?"([^"]+)"')
    _TYPE_RE = re.compile(r"^\s*type\s+([A-Za-z_]\w*)(?:\s*\[[^\]]+\])?\s+(struct|interface)\b")
    _FUNC_HEAD_RE = re.compile(
        r"^\s*func\s+"
        r"(?:\(\s*(?:[A-Za-z_]\w*\s+)?\*?([A-Za-z_]\w*)(?:\s*\[[^\]]+\])?\s*\)\s*)?"
        r"([A-Za-z_]\w*)(?:\s*\[[^\]]+\])?\s*(?=\()"
    )

    @classmethod
    def _parse_go_func(cls, window: str) -> tuple[str | None, str, list[str], str | None] | None:
        m = cls._FUNC_HEAD_RE.match(window)
        if not m:
            return None
        recv, name = m.group(1), m.group(2)
        parsed_params = _extract_balanced_parens(window, m.end())
        if parsed_params is None:
            return None
        raw_p, after_p = parsed_params
        rest = window[after_p:]
        brace_idx = rest.find("{")
        if brace_idx == -1:
            return None
        ret_raw = " ".join(rest[:brace_idx].split()) or None
        return recv, name, _split_params(raw_p), ret_raw

    def extract(self, file_path: str, source: str) -> FileAnalysis:
        clean = _strip_comments_preserve_lines(source)
        clean_lines = clean.splitlines()
        raw_lines = source.splitlines()

        imports: list[str] = []
        symbols: list[SymbolInfo] = []
        in_import_block = False
        brace_depth = 0

        for idx, raw_line in enumerate(raw_lines):
            lineno = idx + 1
            cur_depth = brace_depth
            clean_line = clean_lines[idx]
            brace_depth = max(0, brace_depth + clean_line.count("{") - clean_line.count("}"))

            stripped_raw = raw_line.strip()
            if stripped_raw.startswith("import ("):
                in_import_block = True
                continue
            if in_import_block:
                if stripped_raw.startswith(")"):
                    in_import_block = False
                    continue
                m_imp = self._IMPORT_LINE_RE.match(raw_line)
                if m_imp:
                    imports.append(m_imp.group(1))
                continue
            if stripped_raw.startswith("import "):
                m_imp = self._IMPORT_LINE_RE.search(raw_line)
                if m_imp:
                    imports.append(m_imp.group(1))
                continue

            # Only scan package-level type & func declarations (skip nested closures/local structs)
            if cur_depth != 0:
                continue

            stripped = clean_line.strip()
            if not stripped:
                continue
            window = _join_signature_window(clean_lines, idx)

            m_type = self._TYPE_RE.match(window)
            if m_type:
                name, kind_str = m_type.group(1), m_type.group(2)
                vis = Visibility.PUBLIC if name[0].isupper() else Visibility.PRIVATE
                kind = SymbolKind.STRUCT if kind_str == "struct" else SymbolKind.INTERFACE
                end_line = _find_block_end_line(clean_lines, idx)
                symbols.append(
                    SymbolInfo(
                        name=name,
                        qualified_name=name,
                        kind=kind,
                        visibility=vis,
                        signature=f"type {name} {kind_str}",
                        params=[],
                        return_type=None,
                        start_line=lineno,
                        end_line=end_line,
                        file_path=file_path,
                    )
                )
                continue

            parsed_fn = self._parse_go_func(window)
            if parsed_fn is not None:
                recv, name, params, ret = parsed_fn
                vis = Visibility.PUBLIC if name[0].isupper() else Visibility.PRIVATE
                qname = f"{recv}.{name}" if recv else name
                kind = SymbolKind.METHOD if recv else SymbolKind.FUNCTION
                end_line = _find_block_end_line(clean_lines, idx)
                recv_str = f"({recv}) " if recv else ""
                ret_str = f" {ret}" if ret else ""
                symbols.append(
                    SymbolInfo(
                        name=name,
                        qualified_name=qname,
                        kind=kind,
                        visibility=vis,
                        signature=f"func {recv_str}{name}({', '.join(params)}){ret_str}",
                        params=params,
                        return_type=ret,
                        start_line=lineno,
                        end_line=end_line,
                        file_path=file_path,
                    )
                )

        return FileAnalysis(
            file_path=file_path,
            language="go",
            backend=self.backend_name,
            imports=list(dict.fromkeys(imports)),
            symbols=symbols,
            references=_extract_references(clean),
        )
