"""L2 Tests: Multi-language AST extraction and breaking-signature detection."""

from __future__ import annotations

from diffstory.ast.base import compute_symbol_changes
from diffstory.ast.registry import analyze_source
from diffstory.ast.treesitter_backend import normalize_treesitter_import
from diffstory.git.parser import parse_unified_diff
from diffstory.models import SymbolChangeKind


def test_python_ast_body_vs_breaking_signature() -> None:
    before_src = """import os

class Calculator:
    def add(self, a: int, b: int) -> int:
        return a + b

    def greet(self, name: str) -> str:
        return name

    def _helper(self, x: int) -> int:
        return x * 2
"""
    after_src = """import os

class Calculator:
    def add(self, a: int, b: int, scale: int) -> int:
        return (a + b) * scale

    def greet(self, name: str, loud: bool = False) -> str:
        return name.upper() if loud else name

    def _helper(self, x: int) -> int:
        return x * 3
"""
    diff = """diff --git a/calc.py b/calc.py
--- a/calc.py
+++ b/calc.py
@@ -4,8 +4,8 @@ class Calculator:
-    def add(self, a: int, b: int) -> int:
-        return a + b
+    def add(self, a: int, b: int, scale: int) -> int:
+        return (a + b) * scale
 
-    def greet(self, name: str) -> str:
-        return name
+    def greet(self, name: str, loud: bool = False) -> str:
+        return name.upper() if loud else name
 
     def _helper(self, x: int) -> int:
-        return x * 2
+        return x * 3
"""
    fdiff = parse_unified_diff(diff)[0]
    before_a = analyze_source("calc.py", before_src, "python")
    after_a = analyze_source("calc.py", after_src, "python")
    changes = compute_symbol_changes(fdiff, before_a, after_a)

    by_name = {c.qualified_name: c for c in changes}
    # Adding a required parameter IS breaking
    assert by_name["Calculator.add"].change_kind == SymbolChangeKind.SIGNATURE_CHANGED
    assert by_name["Calculator.add"].is_breaking is True

    # Adding a trailing optional parameter with default value is backward-compatible (NOT breaking)
    assert by_name["Calculator.greet"].change_kind == SymbolChangeKind.SIGNATURE_CHANGED
    assert by_name["Calculator.greet"].is_breaking is False

    assert by_name["Calculator._helper"].change_kind == SymbolChangeKind.MODIFIED
    assert by_name["Calculator._helper"].is_breaking is False


def test_java_and_cpp_structural_extractors_ignore_method_body_statements() -> None:
    """Ensure `throw new ...` and calls inside method bodies are never extracted as methods."""
    java_src = """package com.demo;

public class Registry {
    public void register(String name) {
        if (name == null) {
            throw new IllegalArgumentException("bad name");
        }
        helperCall(name);
    }
}
"""
    java_analysis = analyze_source("src/Registry.java", java_src, "java")
    java_qnames = {s.qualified_name for s in java_analysis.symbols}
    assert java_qnames == {"Registry", "Registry.register"}

    cpp_src = """namespace demo {
class Engine {
public:
    int run(int x) {
        if (x < 0) {
            throw std::runtime_error("neg");
        }
        return helper(x);
    }
};
}
"""
    cpp_analysis = analyze_source("src/engine.cpp", cpp_src, "cpp")
    cpp_names = {s.name for s in cpp_analysis.symbols}
    assert "Engine" in cpp_names
    assert "run" in cpp_names
    assert "runtime_error" not in cpp_names
    assert "helper" not in cpp_names


def test_java_breaking_signature_and_overload_handling() -> None:
    before_src = """package com.agentsflex.mcp;

import com.agentsflex.core.Tool;

public class McpSchemaConverter {
    public Tool convert(String json) {
        return null;
    }

    public Tool convert(String json, int depth) {
        return null;
    }
}
"""
    after_src = """package com.agentsflex.mcp;

import com.agentsflex.core.Tool;

public class McpSchemaConverter {
    public Tool convert(String json, boolean strict) {
        return null;
    }

    public Tool convert(String json, int depth) {
        return null;
    }
}
"""
    diff = """diff --git a/src/McpSchemaConverter.java b/src/McpSchemaConverter.java
--- a/src/McpSchemaConverter.java
+++ b/src/McpSchemaConverter.java
@@ -6,3 +6,3 @@ public class McpSchemaConverter {
-    public Tool convert(String json) {
+    public Tool convert(String json, boolean strict) {
         return null;
     }
"""
    fdiff = parse_unified_diff(diff)[0]
    before_a = analyze_source("src/McpSchemaConverter.java", before_src, "java")
    after_a = analyze_source("src/McpSchemaConverter.java", after_src, "java")
    changes = compute_symbol_changes(fdiff, before_a, after_a)

    assert len([c for c in changes if c.qualified_name == "McpSchemaConverter.convert"]) == 1
    conv = next(c for c in changes if c.qualified_name == "McpSchemaConverter.convert")
    assert conv.change_kind == SymbolChangeKind.SIGNATURE_CHANGED
    assert conv.is_breaking is True
    assert "strict" in (conv.new_signature or "")


def test_typescript_cpp_and_go_extractors() -> None:
    ts_src = """import { Client } from './client';

export class AuthService {
  public async verifyToken(token: string): Promise<boolean> {
    return token.length > 0;
  }
}

export const formatUser = (id: number, name: string): string => {
  return `${id}:${name}`;
};
"""
    ts_analysis = analyze_source("src/auth.ts", ts_src, "typescript")
    ts_names = {s.qualified_name for s in ts_analysis.symbols}
    assert "AuthService" in ts_names
    assert "AuthService.verifyToken" in ts_names
    assert "formatUser" in ts_names
    assert "./client" in ts_analysis.imports

    cpp_src = """#include "vector_index.hpp"

namespace vec {
class Index {
public:
    int search(const float* query, int k) const {
        return k;
    }
};
}
"""
    cpp_analysis = analyze_source("src/index.cpp", cpp_src, "cpp")
    cpp_names = {s.name for s in cpp_analysis.symbols}
    assert "Index" in cpp_names
    assert "search" in cpp_names
    assert "vector_index.hpp" in cpp_analysis.imports

    go_src = """package router

import (
    "context"
    "net/http"
)

type Gateway struct{}

func (g *Gateway) RouteRequest(ctx context.Context, req *http.Request) error {
    return nil
}
"""
    go_analysis = analyze_source("pkg/router.go", go_src, "go")
    go_names = {s.qualified_name for s in go_analysis.symbols}
    assert "Gateway" in go_names
    assert "Gateway.RouteRequest" in go_names
    assert "net/http" in go_analysis.imports


def test_normalize_treesitter_imports_across_languages() -> None:
    """Verify raw Tree-sitter import statements normalize to graph-matchable module paths."""
    assert normalize_treesitter_import("python", "from a.b import c, d as e") == [
        "a.b",
        "a.b.c",
        "a.b.d",
    ]
    assert normalize_treesitter_import("python", "from . import helper") == [".", ".helper"]
    assert normalize_treesitter_import("python", "import os, sys as s") == ["os", "sys"]
    assert normalize_treesitter_import("java", "import static com.agentsflex.mcp.McpTool.convert;") == [
        "com.agentsflex.mcp.McpTool.convert"
    ]
    assert normalize_treesitter_import("typescript", "import { Client } from './client';") == [
        "./client"
    ]
    assert normalize_treesitter_import("javascript", 'const _ = require("lodash");') == ["lodash"]
    assert normalize_treesitter_import("cpp", '#include "vector_index.hpp"') == ["vector_index.hpp"]
    assert normalize_treesitter_import("cpp", "#include <vector>") == ["vector"]
    assert normalize_treesitter_import("go", 'import (\n    "context"\n    "net/http"\n)') == [
        "context",
        "net/http",
    ]


def test_python_decorator_removal_model_field_breaking_and_no_neighbor_false_positive() -> None:
    """Verify decorator/schema-field breaking detection and exact deletion line attribution."""
    before_src = """class UserSchema:
    id: int
    email: str

def untouched_neighbor() -> int:
    return 1

@login_required
def delete_account(user_id: int) -> bool:
    extra = user_id + 1
    return extra > 0
"""
    after_src = """class UserSchema:
    id: int

def untouched_neighbor() -> int:
    return 1

def delete_account(user_id: int) -> bool:
    return user_id > 0
"""
    diff = """diff --git a/src/users.py b/src/users.py
--- a/src/users.py
+++ b/src/users.py
@@ -1,11 +1,8 @@
 class UserSchema:
     id: int
-    email: str
 
 def untouched_neighbor() -> int:
     return 1
 
-@login_required
 def delete_account(user_id: int) -> bool:
-    extra = user_id + 1
-    return extra > 0
+    return user_id > 0
"""
    fdiff = parse_unified_diff(diff)[0]
    before_a = analyze_source("src/users.py", before_src, "python")
    after_a = analyze_source("src/users.py", after_src, "python")
    changes = compute_symbol_changes(fdiff, before_a, after_a)
    by_name = {c.qualified_name: c for c in changes}

    # Removed dataclass/model field `email: str` -> BREAKING
    assert by_name["UserSchema"].change_kind == SymbolChangeKind.SIGNATURE_CHANGED
    assert by_name["UserSchema"].is_breaking is True

    # Removed `@login_required` decorator -> BREAKING
    assert by_name["delete_account"].change_kind == SymbolChangeKind.SIGNATURE_CHANGED
    assert by_name["delete_account"].is_breaking is True

    # Untouched function sitting between deletions MUST NOT be falsely flagged
    assert "untouched_neighbor" not in by_name


def test_typescript_type_alias_and_interface_methods() -> None:
    ts_src = """export type Role = 'admin' | 'member';

export interface AuthGateway {
  verifySession(
    token: string,
    strict: boolean
  ): Promise<boolean>;
}
"""
    analysis = analyze_source("src/auth_types.ts", ts_src, "typescript")
    qnames = {s.qualified_name for s in analysis.symbols}
    assert "Role" in qnames
    assert "AuthGateway" in qnames
    assert "AuthGateway.verifySession" in qnames


def test_java_param_rename_is_non_breaking_and_python_kwonly_tightening_is_breaking() -> None:
    """Verify positional param rename in Java is safe, while Python `*` tightening IS breaking."""
    java_before = """public class Converter {
    public String convert(String json) {
        return json;
    }
}
"""
    java_after = """public class Converter {
    public String convert(final String rawJson) {
        return rawJson;
    }
}
"""
    java_diff = """diff --git a/src/Converter.java b/src/Converter.java
--- a/src/Converter.java
+++ b/src/Converter.java
@@ -2,2 +2,2 @@ public class Converter {
-    public String convert(String json) {
-        return json;
+    public String convert(final String rawJson) {
+        return rawJson;
"""
    fdiff_j = parse_unified_diff(java_diff)[0]
    j_changes = compute_symbol_changes(
        fdiff_j,
        analyze_source("src/Converter.java", java_before, "java"),
        analyze_source("src/Converter.java", java_after, "java"),
    )
    conv = next(c for c in j_changes if c.qualified_name == "Converter.convert")
    assert conv.change_kind == SymbolChangeKind.SIGNATURE_CHANGED
    assert conv.is_breaking is False

    py_before = """def fetch(url: str, timeout: int = 5) -> str:
    return url

def ping(host: str) -> bool:
    return True
"""
    py_after = """def fetch(url: str, *, timeout: int = 5) -> str:
    return url

def ping(host: str, *, retries: int = 1) -> bool:
    return True
"""
    py_diff = """diff --git a/src/net.py b/src/net.py
--- a/src/net.py
+++ b/src/net.py
@@ -1,5 +1,5 @@
-def fetch(url: str, timeout: int = 5) -> str:
+def fetch(url: str, *, timeout: int = 5) -> str:
     return url
 
-def ping(host: str) -> bool:
+def ping(host: str, *, retries: int = 1) -> bool:
     return True
"""
    fdiff_p = parse_unified_diff(py_diff)[0]
    p_changes = compute_symbol_changes(
        fdiff_p,
        analyze_source("src/net.py", py_before, "python"),
        analyze_source("src/net.py", py_after, "python"),
    )
    by_p = {c.qualified_name: c for c in p_changes}
    # Moving existing positional `timeout` past `*` breaks positional calls `fetch(u, 10)`
    assert by_p["fetch"].is_breaking is True
    # Appending brand-new optional kw-only `*, retries: int = 1` is backward-compatible
    assert by_p["ping"].is_breaking is False


def test_python_adding_type_annotations_is_non_breaking() -> None:
    """Verify purely adding Python type annotations is NOT flagged as breaking, while changing them IS."""
    before_src = """def legacy_add(a, b):
    return a + b

def strict_fn(x: int) -> int:
    return x
"""
    after_src = """def legacy_add(a: int, b: int) -> int:
    return a + b

def strict_fn(x: str) -> int:
    return len(x)
"""
    diff = """diff --git a/src/typing_mod.py b/src/typing_mod.py
--- a/src/typing_mod.py
+++ b/src/typing_mod.py
@@ -1,5 +1,5 @@
-def legacy_add(a, b):
+def legacy_add(a: int, b: int) -> int:
     return a + b
 
-def strict_fn(x: int) -> int:
-    return x
+def strict_fn(x: str) -> int:
+    return len(x)
"""
    fdiff = parse_unified_diff(diff)[0]
    changes = compute_symbol_changes(
        fdiff,
        analyze_source("src/typing_mod.py", before_src, "python"),
        analyze_source("src/typing_mod.py", after_src, "python"),
    )
    by_name = {c.qualified_name: c for c in changes}
    assert by_name["legacy_add"].change_kind == SymbolChangeKind.SIGNATURE_CHANGED
    assert by_name["legacy_add"].is_breaking is False
    assert by_name["strict_fn"].change_kind == SymbolChangeKind.SIGNATURE_CHANGED
    assert by_name["strict_fn"].is_breaking is True


def test_java_inline_annotations_and_record_components_breaking_detection() -> None:
    """Verify single-line Java `@Override` methods and `record` component contracts are extracted."""
    java_before = """public record UserDto(String id, int age) {}

public class Worker {
    @Override public String execute(int retries) {
        return "ok";
    }
}
"""
    java_after = """public record UserDto(String id, int age, String tenantId) {}

public class Worker {
    @Override public String execute(int retries, boolean strict) {
        return "ok";
    }
}
"""
    diff = """diff --git a/src/Worker.java b/src/Worker.java
--- a/src/Worker.java
+++ b/src/Worker.java
@@ -1,6 +1,6 @@
-public record UserDto(String id, int age) {}
+public record UserDto(String id, int age, String tenantId) {}
 
 public class Worker {
-    @Override public String execute(int retries) {
+    @Override public String execute(int retries, boolean strict) {
         return "ok";
     }
"""
    fdiff = parse_unified_diff(diff)[0]
    before_a = analyze_source("src/Worker.java", java_before, "java")
    after_a = analyze_source("src/Worker.java", java_after, "java")

    assert any(s.qualified_name == "Worker.execute" for s in before_a.symbols)
    rec = next(s for s in before_a.symbols if s.qualified_name == "UserDto")
    assert rec.params == ["String id", "int age"]
    assert rec.fields == ["id: String", "age: int"]

    changes = compute_symbol_changes(fdiff, before_a, after_a)
    by_name = {c.qualified_name: c for c in changes}
    assert by_name["Worker.execute"].is_breaking is True
    assert by_name["UserDto"].is_breaking is True


def test_go_generics_unnamed_receiver_and_brace_depth_isolation() -> None:
    """Verify Go 1.18+ generics, unnamed receivers, func-typed params, and inner struct isolation."""
    go_src = """package store

type Store[T any] struct {
    items []T
}

func (s *Store[T]) Get(id string) (T, error) {
    type localHelper struct { x int }
    var zero T
    return zero, nil
}

func (*Gateway) Close() error {
    return nil
}

func Map[T any, U any](items []T, fn func(T) U) []U {
    return nil
}
"""
    analysis = analyze_source("pkg/store.go", go_src, "go")
    by_q = {s.qualified_name: s for s in analysis.symbols}
    assert "Store" in by_q
    assert "Store.Get" in by_q
    assert by_q["Store.Get"].params == ["id string"]
    assert by_q["Store.Get"].return_type == "(T, error)"
    assert "Gateway.Close" in by_q
    assert "Map" in by_q
    assert by_q["Map"].params == ["items []T", "fn func(T) U"]
    # Local struct inside function body must NOT leak into package-level symbols
    assert "localHelper" not in by_q


def test_treesitter_ast_walker_cpp_params_go_receiver_java_record_ts_alias_and_py_decorators() -> None:
    """Exercise `_extract_from_tree_root` directly on Tree-sitter-shaped AST trees across languages."""
    from dataclasses import dataclass, field

    from diffstory.ast.treesitter_backend import _extract_from_tree_root

    @dataclass
    class FakeNode:
        type: str
        start_byte: int
        end_byte: int
        start_point: tuple[int, int] = (0, 0)
        end_point: tuple[int, int] = (0, 0)
        children: list[FakeNode] = field(default_factory=list)
        fields: dict[str, FakeNode] = field(default_factory=dict)

        def child_by_field_name(self, name: str) -> FakeNode | None:
            return self.fields.get(name)

    def span(src: bytes, sub: bytes, ntype: str, **kwargs: object) -> FakeNode:
        idx = src.index(sub)
        return FakeNode(
            type=ntype,
            start_byte=idx,
            end_byte=idx + len(sub),
            start_point=(src[:idx].count(b"\n"), 0),
            end_point=(src[: idx + len(sub)].count(b"\n"), 0),
            **kwargs,  # type: ignore[arg-type]
        )

    # 1. C++ function_definition with nested declarator -> function_declarator -> parameters
    cpp_src = b"int Engine::run(int steps, bool strict) { return steps; }"
    cpp_params = span(cpp_src, b"(int steps, bool strict)", "parameter_list")
    cpp_id = span(cpp_src, b"Engine::run", "qualified_identifier")
    cpp_fn_decl = span(
        cpp_src,
        b"Engine::run(int steps, bool strict)",
        "function_declarator",
        fields={"declarator": cpp_id, "parameters": cpp_params},
    )
    cpp_ret = span(cpp_src, b"int", "primitive_type")
    cpp_body = span(cpp_src, b"{ return steps; }", "compound_statement")
    cpp_fn = span(
        cpp_src,
        cpp_src,
        "function_definition",
        fields={"type": cpp_ret, "declarator": cpp_fn_decl, "body": cpp_body},
    )
    cpp_root = FakeNode("translation_unit", 0, len(cpp_src), children=[cpp_fn])
    cpp_res = _extract_from_tree_root(cpp_root, cpp_src, file_path="src/engine.cpp", language="cpp")
    assert len(cpp_res.symbols) == 1
    assert cpp_res.symbols[0].qualified_name == "Engine::run"
    assert cpp_res.symbols[0].params == ["int steps", "bool strict"]

    # 2. Go method_declaration with generic receiver `(s *Store[T])`
    go_src = b"func (s *Store[T]) Get(id string) error { return nil }"
    go_recv = span(go_src, b"(s *Store[T])", "parameter_list")
    go_name = span(go_src, b"Get", "field_identifier")
    go_params = span(go_src, b"(id string)", "parameter_list")
    go_res_node = span(go_src, b"error", "type_identifier")
    go_body = span(go_src, b"{ return nil }", "block")
    go_meth = span(
        go_src,
        go_src,
        "method_declaration",
        fields={"receiver": go_recv, "name": go_name, "parameters": go_params, "result": go_res_node, "body": go_body},
    )
    go_root = FakeNode("source_file", 0, len(go_src), children=[go_meth])
    go_res = _extract_from_tree_root(go_root, go_src, file_path="pkg/store.go", language="go")
    assert go_res.symbols[0].qualified_name == "Store.Get"
    assert go_res.symbols[0].kind.value == "method"
    assert go_res.symbols[0].params == ["id string"]

    # 3. Java record_declaration + Python decorated_definition + TS export type alias
    java_src = b"public record UserDto(String id, int age) {}"
    java_rec = span(
        java_src,
        java_src,
        "record_declaration",
        fields={
            "name": span(java_src, b"UserDto", "identifier"),
            "parameters": span(java_src, b"(String id, int age)", "formal_parameters"),
            "body": span(java_src, b"{}", "class_body"),
        },
    )
    java_res = _extract_from_tree_root(
        FakeNode("program", 0, len(java_src), children=[java_rec]),
        java_src,
        file_path="src/UserDto.java",
        language="java",
    )
    assert java_res.symbols[0].params == ["String id", "int age"]
    assert java_res.symbols[0].fields == ["id: String", "age: int"]

    py_src = b"@login_required\ndef delete_user(uid: str) -> bool:\n    return True\n"
    py_dec = span(py_src, b"@login_required", "decorator")
    py_fn = span(
        py_src,
        b"def delete_user(uid: str) -> bool:\n    return True",
        "function_definition",
        fields={
            "name": span(py_src, b"delete_user", "identifier"),
            "parameters": span(py_src, b"(uid: str)", "parameters"),
            "return_type": span(py_src, b"bool", "type"),
            "body": span(py_src, b"return True", "block"),
        },
    )
    py_wrapped = FakeNode("decorated_definition", 0, len(py_src), children=[py_dec, py_fn])
    py_res = _extract_from_tree_root(
        FakeNode("module", 0, len(py_src), children=[py_wrapped]),
        py_src,
        file_path="src/auth.py",
        language="python",
    )
    assert py_res.symbols[0].decorators == ["login_required"]
    assert py_res.symbols[0].params == ["uid: str"]

    ts_src = b"export type Role = 'admin' | 'user';"
    ts_alias = span(
        ts_src,
        b"type Role = 'admin' | 'user';",
        "type_alias_declaration",
        fields={
            "name": span(ts_src, b"Role", "type_identifier"),
            "value": span(ts_src, b"'admin' | 'user'", "union_type"),
        },
    )
    ts_exp = FakeNode("export_statement", 0, len(ts_src), children=[ts_alias])
    ts_res = _extract_from_tree_root(
        FakeNode("program", 0, len(ts_src), children=[ts_exp]),
        ts_src,
        file_path="src/types.ts",
        language="typescript",
    )
    assert ts_res.symbols[0].qualified_name == "Role"
    assert ts_res.symbols[0].visibility.value == "public"
    assert ts_res.symbols[0].return_type == "'admin' | 'user'"


def test_python_relative_import_dot_level_exactness() -> None:
    """Verify `from . import utils` emits `.utils` (single dot) and resolves to sibling module."""
    from diffstory.graph.builder import _import_matches_target

    py_src = """from . import utils
from .. import config
from .models import User
"""
    analysis = analyze_source("pkg/sub/caller.py", py_src, "python")
    assert ".utils" in analysis.imports
    assert "..utils" not in analysis.imports
    assert "..config" in analysis.imports
    assert "...config" not in analysis.imports
    assert ".models" in analysis.imports
    assert ".models.User" in analysis.imports

    assert any(_import_matches_target(imp, "pkg/sub/caller.py", "pkg/sub/utils.py") for imp in analysis.imports)
    assert any(_import_matches_target(imp, "pkg/sub/caller.py", "pkg/config.py") for imp in analysis.imports)
    assert not any(_import_matches_target(imp, "pkg/sub/caller.py", "other/utils.py") for imp in analysis.imports)


def test_cpp_ctor_dtor_pointer_attached_ts_abstract_callbacks_and_go_shared_params() -> None:
    """Verify C++ ctors/dtors/pointer-attached fns, TS abstract/callback params, and Go shared-type params."""
    # 1. C++ constructor, destructor, initializer list, and `int *getHandle()`
    cpp_before = """class Server {
public:
    explicit Server(int port);
    virtual ~Server();
    int *getHandle() const;
};
"""
    cpp_after = """class Server {
public:
    explicit Server(int port, bool tls);
    virtual ~Server();
    int *getHandle() const;
};
"""
    cpp_diff = """diff --git a/src/server.hpp b/src/server.hpp
--- a/src/server.hpp
+++ b/src/server.hpp
@@ -2,3 +2,3 @@ class Server {
 public:
-    explicit Server(int port);
+    explicit Server(int port, bool tls);
     virtual ~Server();
"""
    cb = analyze_source("src/server.hpp", cpp_before, "cpp")
    ca = analyze_source("src/server.hpp", cpp_after, "cpp")
    qnames = {s.qualified_name for s in cb.symbols}
    assert {"Server::Server", "Server::~Server", "Server::getHandle"}.issubset(qnames)
    cpp_changes = compute_symbol_changes(parse_unified_diff(cpp_diff)[0], cb, ca)
    ctor_ch = next(c for c in cpp_changes if c.qualified_name == "Server::Server")
    assert ctor_ch.is_breaking is True

    # 2. TypeScript abstract/override methods + callback-typed parameters `(x: number) => void`
    ts_src = """export abstract class BaseAuth {
    public abstract verify(token: string, onErr: (code: number) => void): boolean;
    public override refresh(): void {}
}

export function runPipeline(cb: (x: number) => void): Promise<void> {
    return Promise.resolve();
}

export const transform = (items: string[], fn: (s: string) => number): number[] => items.map(fn);
"""
    ts_a = analyze_source("src/auth.ts", ts_src, "typescript")
    ts_q = {s.qualified_name for s in ts_a.symbols}
    assert {"BaseAuth", "BaseAuth.verify", "BaseAuth.refresh", "runPipeline", "transform"}.issubset(ts_q)

    # 3. Go shared-type parameter rename (`a, b int` -> `x, y int` or `a int, b int`) is NON-breaking; type change IS breaking
    go_before = "package calc\n\nfunc Add(a, b int) int {\n    return a + b\n}\n"
    go_rename = "package calc\n\nfunc Add(x, y int) int {\n    return x + y\n}\n"
    go_expand = "package calc\n\nfunc Add(a int, b int) int {\n    return a + b\n}\n"
    go_break = "package calc\n\nfunc Add(a, b int64) int64 {\n    return a + b\n}\n"

    go_diff = """diff --git a/calc.go b/calc.go
--- a/calc.go
+++ b/calc.go
@@ -3,1 +3,1 @@ package calc
-func Add(a, b int) int {
+func Add(x, y int) int {
"""
    fdiff_go = parse_unified_diff(go_diff)[0]
    a_before = analyze_source("calc.go", go_before, "go")
    ch_rename = compute_symbol_changes(fdiff_go, a_before, analyze_source("calc.go", go_rename, "go"))
    ch_expand = compute_symbol_changes(fdiff_go, a_before, analyze_source("calc.go", go_expand, "go"))
    ch_break = compute_symbol_changes(fdiff_go, a_before, analyze_source("calc.go", go_break, "go"))
    assert next(c for c in ch_rename if c.qualified_name == "Add").is_breaking is False
    assert next(c for c in ch_expand if c.qualified_name == "Add").is_breaking is False
    assert next(c for c in ch_break if c.qualified_name == "Add").is_breaking is True
