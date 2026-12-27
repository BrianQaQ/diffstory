"""Exact Python AST extractor built on Python's standard library `ast` module."""

from __future__ import annotations

import ast

from diffstory.ast.base import LanguageExtractor
from diffstory.models import FileAnalysis, SymbolInfo, SymbolKind, Visibility


def _py_visibility(name: str) -> Visibility:
    if name.startswith("__") and name.endswith("__"):
        return Visibility.PUBLIC
    if name.startswith("__"):
        return Visibility.PRIVATE
    if name.startswith("_"):
        return Visibility.INTERNAL
    return Visibility.PUBLIC


def _unparse_safe(node: ast.AST | None) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def _format_arg(arg: ast.arg, default: ast.expr | None = None) -> str:
    parts = [arg.arg]
    if arg.annotation is not None:
        parts.append(f": {_unparse_safe(arg.annotation)}")
    if default is not None:
        parts.append(f" = {_unparse_safe(default)}")
    return "".join(parts)


def _format_arguments(args: ast.arguments) -> list[str]:
    result: list[str] = []
    pos_all = [*args.posonlyargs, *args.args]
    num_pos = len(pos_all)
    num_defaults = len(args.defaults)
    default_offset = num_pos - num_defaults

    for idx, arg in enumerate(pos_all):
        default = args.defaults[idx - default_offset] if idx >= default_offset else None
        result.append(_format_arg(arg, default))
        if args.posonlyargs and idx == len(args.posonlyargs) - 1:
            result.append("/")

    if args.vararg is not None:
        result.append("*" + _format_arg(args.vararg))
    elif args.kwonlyargs:
        result.append("*")

    for kwarg, kwdef in zip(args.kwonlyargs, args.kw_defaults, strict=False):
        result.append(_format_arg(kwarg, kwdef))

    if args.kwarg is not None:
        result.append("**" + _format_arg(args.kwarg))

    return result


class PythonAstExtractor(LanguageExtractor):
    """Zero-dependency exact AST extractor for Python source files."""

    backend_name = "python-stdlib-ast"

    def extract(self, file_path: str, source: str) -> FileAnalysis:
        if not source.strip():
            return FileAnalysis(file_path=file_path, language="python", backend=self.backend_name)
        try:
            tree = ast.parse(source, filename=file_path)
        except SyntaxError:
            return FileAnalysis(file_path=file_path, language="python", backend=self.backend_name)

        imports: list[str] = []
        symbols: list[SymbolInfo] = []
        references: set[str] = set()

        def visit_body(body: list[ast.stmt], class_stack: list[str]) -> None:
            for node in body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imports.append(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    prefix = "." * node.level + mod
                    if prefix:
                        imports.append(prefix)
                    for alias in node.names:
                        if alias.name != "*":
                            if prefix.endswith("."):
                                imports.append(f"{prefix}{alias.name}")
                            elif prefix:
                                imports.append(f"{prefix}.{alias.name}")
                            else:
                                imports.append(alias.name)
                elif isinstance(node, ast.ClassDef):
                    qname = ".".join([*class_stack, node.name])
                    bases = [_unparse_safe(b) for b in node.bases]
                    base_str = f"({', '.join(bases)})" if bases else ""
                    decorators = [f"@{_unparse_safe(d)}" for d in node.decorator_list if _unparse_safe(d)]
                    class_fields: list[str] = []
                    for stmt in node.body:
                        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                            fname = stmt.target.id
                            if not fname.startswith("_"):
                                ftype = _unparse_safe(stmt.annotation)
                                fval = f" = {_unparse_safe(stmt.value)}" if stmt.value is not None else ""
                                class_fields.append(f"{fname}: {ftype}{fval}" if ftype else f"{fname}{fval}")
                    symbols.append(
                        SymbolInfo(
                            name=node.name,
                            qualified_name=qname,
                            kind=SymbolKind.CLASS,
                            visibility=_py_visibility(node.name),
                            signature=f"class {node.name}{base_str}",
                            params=bases,
                            return_type=None,
                            decorators=decorators,
                            fields=class_fields,
                            start_line=node.lineno,
                            end_line=node.end_lineno or node.lineno,
                            file_path=file_path,
                        )
                    )
                    visit_body(node.body, [*class_stack, node.name])
                elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    qname = ".".join([*class_stack, node.name])
                    params = _format_arguments(node.args)
                    ret = _unparse_safe(node.returns) or None
                    decorators = [f"@{_unparse_safe(d)}" for d in node.decorator_list if _unparse_safe(d)]
                    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
                    ret_part = f" -> {ret}" if ret else ""
                    sig = f"{prefix}{node.name}({', '.join(params)}){ret_part}"
                    kind = SymbolKind.METHOD if class_stack else SymbolKind.FUNCTION
                    symbols.append(
                        SymbolInfo(
                            name=node.name,
                            qualified_name=qname,
                            kind=kind,
                            visibility=_py_visibility(node.name),
                            signature=sig,
                            params=params,
                            return_type=ret,
                            decorators=decorators,
                            start_line=node.lineno,
                            end_line=node.end_lineno or node.lineno,
                            file_path=file_path,
                        )
                    )

        visit_body(tree.body, [])

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    references.add(node.func.id)
                elif isinstance(node.func, ast.Attribute):
                    references.add(node.func.attr)
            elif isinstance(node, ast.ClassDef):
                for base in node.bases:
                    if isinstance(base, ast.Name):
                        references.add(base.id)
                    elif isinstance(base, ast.Attribute):
                        references.add(base.attr)

        return FileAnalysis(
            file_path=file_path,
            language="python",
            backend=self.backend_name,
            imports=list(dict.fromkeys(imports)),
            symbols=symbols,
            references=sorted(references),
        )
