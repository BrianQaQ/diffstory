"""Optional native Tree-sitter AST backend.

Automatically activates when `tree-sitter` and `tree-sitter-language-pack` are installed.
"""

from __future__ import annotations

import re
from typing import Any

from diffstory.ast.base import LanguageExtractor
from diffstory.ast.structural import _split_params
from diffstory.models import FileAnalysis, SymbolInfo, SymbolKind, Visibility

_TS_PACK_AVAILABLE = False
_get_parser: Any = None

try:
    from tree_sitter_language_pack import get_parser as _ts_get_parser

    _get_parser = _ts_get_parser
    _TS_PACK_AVAILABLE = True
except Exception:
    _TS_PACK_AVAILABLE = False


def treesitter_available() -> bool:
    return _TS_PACK_AVAILABLE


_PY_FROM_RE = re.compile(r"^\s*from\s+(\.*[\w.]*)\s+import\s+(.+)$")
_PY_IMP_RE = re.compile(r"^\s*import\s+(.+)$")
_JAVA_IMP_RE = re.compile(r"^\s*import\s+(?:static\s+)?([\w.*]+)\s*;")
_JS_IMP_RE = re.compile(r"""(?:from\s+|import\s+|require\s*\(\s*)['"]([^'"]+)['"]""")
_CPP_INC_RE = re.compile(r'^\s*#include\s+[<"]([^>"]+)[>"]')
_GO_IMP_RE = re.compile(r'"([^"]+)"')


def normalize_treesitter_import(language: str, raw_statement: str) -> list[str]:
    """Normalize a raw Tree-sitter import AST node text into clean module/path strings."""
    lang = language.lower()
    text = " ".join(raw_statement.strip().splitlines()).strip()
    if not text:
        return []

    if lang == "python":
        m_from = _PY_FROM_RE.match(text)
        if m_from:
            mod = m_from.group(1).strip()
            names_part = m_from.group(2).strip().strip("()")
            out: list[str] = [mod] if mod else []
            for item in names_part.split(","):
                name = item.strip().split(" as ")[0].strip()
                if name and name != "*":
                    if not mod:
                        out.append(name)
                    elif mod.endswith("."):
                        out.append(f"{mod}{name}")
                    else:
                        out.append(f"{mod}.{name}")
            return out
        m_imp = _PY_IMP_RE.match(text)
        if m_imp:
            return [
                item.strip().split(" as ")[0].strip()
                for item in m_imp.group(1).split(",")
                if item.strip()
            ]
        return []

    if lang == "java":
        m_java = _JAVA_IMP_RE.match(text)
        return [m_java.group(1)] if m_java else []

    if lang in ("typescript", "javascript"):
        return _JS_IMP_RE.findall(text)

    if lang in ("cpp", "c"):
        m_cpp = _CPP_INC_RE.match(text)
        return [m_cpp.group(1)] if m_cpp else []

    if lang == "go":
        return _GO_IMP_RE.findall(text)

    return [text]


_LANG_TO_TS_NAME: dict[str, str] = {
    "python": "python",
    "java": "java",
    "typescript": "typescript",
    "javascript": "javascript",
    "cpp": "cpp",
    "c": "c",
    "go": "go",
}


_GO_RECV_TYPE_RE = re.compile(r"\*?([A-Za-z_]\w*)(?:\s*\[[^\]]+\])?\s*\)")


def _extract_cpp_declarator_info(node: Any, text_of: Any) -> tuple[str, str | None, Any]:
    """Unwrap nested C++ declarators (`pointer_declarator`, `function_declarator`, etc.).

    Returns `(short_name, owner_scope_or_none, parameters_node_or_none)`.
    """
    params_node = node.child_by_field_name("parameters")
    cur = node.child_by_field_name("declarator")
    depth = 0
    while cur is not None and depth < 8:
        depth += 1
        if params_node is None:
            cand_params = cur.child_by_field_name("parameters")
            if cand_params is not None:
                params_node = cand_params
        inner = cur.child_by_field_name("declarator")
        if inner is None:
            break
        cur = inner

    raw_name = text_of(cur).strip() if cur is not None else ""
    raw_name = raw_name.split("(")[0].strip()
    owner: str | None = None
    if "::" in raw_name:
        parts = [p.strip() for p in raw_name.split("::") if p.strip()]
        if len(parts) >= 2:
            owner = "::".join(parts[:-1])
            raw_name = parts[-1]
    return raw_name, owner, params_node


def _extract_go_receiver_type(receiver_text: str) -> str | None:
    """Extract the receiver type identifier from Go `(s *Store[T])` or `(*Gateway)`."""
    m = _GO_RECV_TYPE_RE.search(receiver_text.strip())
    return m.group(1) if m else None


def _extract_header_before_body(node: Any, text_of: Any) -> str:
    """Return single-line declaration header text before the block body."""
    body = node.child_by_field_name("body")
    full_text = text_of(node)
    if body is not None:
        body_text = text_of(body)
        if body_text and body_text in full_text:
            idx = full_text.find(body_text)
            if idx > 0:
                return " ".join(full_text[:idx].split()).rstrip("{").rstrip(":").strip()
    # Fallback: take text up to first `{` or newline
    brace_idx = full_text.find("{")
    if brace_idx > 0:
        return " ".join(full_text[:brace_idx].split()).strip()
    return full_text.splitlines()[0].strip().rstrip("{").strip() if full_text else ""


def _parse_java_record_fields(params: list[str]) -> list[str]:
    """Convert Java record header params (`String id`, `final int age`) into `name: Type` fields."""
    fields: list[str] = []
    for raw in params:
        cleaned = re.sub(r"@\w+(?:\([^)]*\))?\s*", "", raw).strip()
        cleaned = re.sub(r"\bfinal\b\s*", "", cleaned).strip()
        tokens = cleaned.rsplit(None, 1)
        if len(tokens) == 2:
            ftype, fname = tokens[0].strip(), tokens[1].strip()
            fields.append(f"{fname}: {ftype}")
    return fields


def _extract_from_tree_root(
    root: Any,
    source_bytes: bytes,
    *,
    file_path: str,
    language: str,
    backend_name: str = "tree-sitter",
) -> FileAnalysis:
    """Walk a Tree-sitter root node (or compatible AST node) to build `FileAnalysis`."""
    imports: list[str] = []
    symbols: list[SymbolInfo] = []
    references: set[str] = set()

    def text_of(node: Any) -> str:
        if node is None:
            return ""
        return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")

    def walk(
        node: Any,
        scope: list[str],
        *,
        inherited_decorators: list[str] | None = None,
        is_exported: bool = False,
    ) -> None:
        ntype = node.type

        # Unwrap export statements (TS/JS) and Python decorated definitions
        if ntype == "export_statement":
            for child in node.children:
                walk(child, scope, inherited_decorators=inherited_decorators, is_exported=True)
            return

        if ntype == "decorated_definition":
            decs: list[str] = []
            for child in node.children:
                if child.type == "decorator":
                    dtxt = text_of(child).strip().lstrip("@").strip()
                    if dtxt:
                        decs.append(dtxt)
            for child in node.children:
                if child.type != "decorator":
                    walk(child, scope, inherited_decorators=decs, is_exported=is_exported)
            return

        # Imports (normalized to clean module/path strings for ImpactGraph matching)
        if ntype in (
            "import_statement",
            "import_from_statement",
            "import_declaration",
            "preproc_include",
            "import_spec",
        ):
            raw_imp = text_of(node).strip()
            if raw_imp:
                imports.extend(normalize_treesitter_import(language, raw_imp))

        # References (calls)
        if ntype in ("call", "call_expression", "method_invocation"):
            fn_node = node.child_by_field_name("function") or node.child_by_field_name("name")
            if fn_node is not None:
                ref_name = text_of(fn_node).split(".")[-1].split("::")[-1].strip()
                if ref_name and ref_name.isidentifier():
                    references.add(ref_name)

        # TypeScript type aliases (`export type Foo = ...`)
        if ntype == "type_alias_declaration":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            name = text_of(name_node).strip()
            if name:
                header = " ".join(text_of(node).split()).rstrip(";").strip()
                rhs = " ".join(text_of(val_node).split()).rstrip(";").strip()[:100] if val_node is not None else None
                if not rhs and "=" in header:
                    rhs = header.split("=", 1)[1].strip()[:100] or None
                vis = Visibility.PUBLIC if is_exported else Visibility.INTERNAL
                qname = ".".join([*scope, name])
                symbols.append(
                    SymbolInfo(
                        name=name,
                        qualified_name=qname,
                        kind=SymbolKind.INTERFACE,
                        visibility=vis,
                        signature=header,
                        params=[],
                        return_type=rhs,
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        file_path=file_path,
                    )
                )
            return

        # Type declarations (including Java `record_declaration`)
        if ntype in (
            "class_definition",
            "class_declaration",
            "record_declaration",
            "interface_declaration",
            "enum_declaration",
            "struct_specifier",
            "class_specifier",
            "type_spec",
        ):
            name_node = node.child_by_field_name("name")
            name = text_of(name_node).strip()
            if name:
                kind = SymbolKind.CLASS
                if "interface" in ntype:
                    kind = SymbolKind.INTERFACE
                elif "enum" in ntype:
                    kind = SymbolKind.ENUM
                elif "struct" in ntype:
                    kind = SymbolKind.STRUCT
                qname = ".".join([*scope, name])
                header_line = _extract_header_before_body(node, text_of)
                header_tokens = header_line.split()
                vis = Visibility.PUBLIC
                if "private" in header_tokens:
                    vis = Visibility.PRIVATE
                elif "protected" in header_tokens:
                    vis = Visibility.PROTECTED
                elif language in ("typescript", "javascript") and not is_exported and not scope:
                    vis = Visibility.INTERNAL
                elif language == "go" and name[0].islower():
                    vis = Visibility.PRIVATE

                rec_params: list[str] = []
                rec_fields: list[str] = []
                if ntype == "record_declaration":
                    pnode = node.child_by_field_name("parameters")
                    praw = text_of(pnode).strip()
                    if praw.startswith("(") and praw.endswith(")"):
                        praw = praw[1:-1]
                    rec_params = _split_params(praw)
                    rec_fields = _parse_java_record_fields(rec_params)

                symbols.append(
                    SymbolInfo(
                        name=name,
                        qualified_name=qname,
                        kind=kind,
                        visibility=vis,
                        signature=header_line,
                        params=rec_params,
                        return_type=None,
                        decorators=list(inherited_decorators or []),
                        fields=rec_fields,
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        file_path=file_path,
                    )
                )
                for child in node.children:
                    walk(child, [*scope, name])
                return

        # TypeScript / JS exported or top-level arrow functions (`export const fn = (...) => ...`)
        if ntype == "variable_declarator" and language in ("typescript", "javascript") and not scope:
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if val_node is not None and val_node.type in ("arrow_function", "function_expression", "function"):
                name = text_of(name_node).strip()
                if name:
                    params_node = val_node.child_by_field_name("parameters")
                    params_raw = text_of(params_node).strip()
                    if params_raw.startswith("(") and params_raw.endswith(")"):
                        params_raw = params_raw[1:-1]
                    params = _split_params(params_raw)
                    ret_node = val_node.child_by_field_name("return_type")
                    ret = text_of(ret_node).strip().lstrip(":").strip() or None
                    vis = Visibility.PUBLIC if is_exported else Visibility.INTERNAL
                    ret_str = f": {ret}" if ret else ""
                    symbols.append(
                        SymbolInfo(
                            name=name,
                            qualified_name=name,
                            kind=SymbolKind.FUNCTION,
                            visibility=vis,
                            signature=f"{'export ' if is_exported else ''}const {name} = ({', '.join(params)}){ret_str} =>",
                            params=params,
                            return_type=ret,
                            start_line=node.start_point[0] + 1,
                            end_line=node.end_point[0] + 1,
                            file_path=file_path,
                        )
                    )
                return

        # Functions & methods
        if ntype in (
            "function_definition",
            "function_declaration",
            "method_declaration",
            "method_definition",
            "constructor_declaration",
        ):
            name_node = node.child_by_field_name("name")
            params_node = node.child_by_field_name("parameters")
            extra_owner: str | None = None

            if name_node is None or (language in ("cpp", "c") and params_node is None):
                cpp_name, cpp_owner, cpp_params = _extract_cpp_declarator_info(node, text_of)
                name = cpp_name if name_node is None else text_of(name_node).strip().split("(")[0].split("::")[-1].strip()
                if cpp_params is not None and params_node is None:
                    params_node = cpp_params
                extra_owner = cpp_owner
            else:
                name = text_of(name_node).strip().split("(")[0].split("::")[-1].strip()

            # Go method receiver (`func (s *Store[T]) Get(...)`)
            if language == "go" and ntype == "method_declaration":
                recv_node = node.child_by_field_name("receiver")
                if recv_node is not None:
                    recv_type = _extract_go_receiver_type(text_of(recv_node))
                    if recv_type:
                        extra_owner = recv_type

            if name:
                params_raw = text_of(params_node).strip()
                if params_raw.startswith("(") and params_raw.endswith(")"):
                    params_raw = params_raw[1:-1]
                params = _split_params(params_raw)

                ret_node = (
                    node.child_by_field_name("return_type")
                    or node.child_by_field_name("type")
                    or node.child_by_field_name("result")
                )
                ret = text_of(ret_node).strip().lstrip(":").lstrip("->").strip() or None
                header = _extract_header_before_body(node, text_of)
                header_tokens = header.split()

                vis = Visibility.PUBLIC
                if "private" in header_tokens:
                    vis = Visibility.PRIVATE
                elif "protected" in header_tokens:
                    vis = Visibility.PROTECTED
                elif language == "python" and name.startswith("_") and not name.endswith("__"):
                    vis = Visibility.INTERNAL
                elif language == "go" and name[0].islower():
                    vis = Visibility.PRIVATE
                elif language in ("typescript", "javascript") and not scope and not is_exported and "export" not in header_tokens:
                    vis = Visibility.INTERNAL

                owner_parts = [*scope]
                if extra_owner and (not owner_parts or owner_parts[-1] != extra_owner):
                    owner_parts.append(extra_owner)
                sep = "::" if (language in ("cpp", "c") and extra_owner and not scope) else "."
                qname = sep.join([*owner_parts, name]) if owner_parts else name
                kind = SymbolKind.METHOD if owner_parts else SymbolKind.FUNCTION
                symbols.append(
                    SymbolInfo(
                        name=name,
                        qualified_name=qname,
                        kind=kind,
                        visibility=vis,
                        signature=header,
                        params=params,
                        return_type=ret,
                        decorators=list(inherited_decorators or []),
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        file_path=file_path,
                    )
                )

        for child in node.children:
            walk(child, scope, is_exported=is_exported if ntype == "lexical_declaration" else False)

    walk(root, [])
    return FileAnalysis(
        file_path=file_path,
        language=language,
        backend=backend_name,
        imports=list(dict.fromkeys(imports)),
        symbols=symbols,
        references=sorted(references),
    )


class TreeSitterExtractor(LanguageExtractor):
    """Tree-sitter powered AST extractor across Python, Java, TS/JS, C++, and Go."""

    backend_name = "tree-sitter"

    def __init__(self, language: str) -> None:
        self.language = language
        self._ts_lang = _LANG_TO_TS_NAME[language]

    def extract(self, file_path: str, source: str) -> FileAnalysis:
        if not _TS_PACK_AVAILABLE or _get_parser is None:
            raise RuntimeError("tree-sitter-language-pack is not installed")

        parser = _get_parser(self._ts_lang)
        source_bytes = source.encode("utf-8", errors="replace")
        tree = parser.parse(source_bytes)
        return _extract_from_tree_root(
            tree.root_node,
            source_bytes,
            file_path=file_path,
            language=self.language,
            backend_name=self.backend_name,
        )
