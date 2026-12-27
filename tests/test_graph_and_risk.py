"""L3 Tests: Impact graph, circular dependency ordering, test pairing, and Risk Radar."""

from __future__ import annotations

from collections.abc import Callable

from diffstory.graph.ordering import compute_reading_order
from diffstory.models import (
    GraphEdge,
    GraphEdgeKind,
    GraphNode,
    GraphNodeKind,
    ImpactGraph,
    RiskCategory,
    RiskSeverity,
)
from diffstory.pipeline import run_pipeline
from tests.conftest import TempGitRepo


def test_cycle_safe_topological_reading_order() -> None:
    graph = ImpactGraph(
        nodes=[
            GraphNode(id="a.py", label="a.py", file_path="a.py", kind=GraphNodeKind.CORE),
            GraphNode(id="b.py", label="b.py", file_path="b.py", kind=GraphNodeKind.CORE),
            GraphNode(id="test_a.py", label="test_a.py", file_path="test_a.py", kind=GraphNodeKind.TEST),
        ],
        edges=[
            GraphEdge(source="a.py", target="b.py", kind=GraphEdgeKind.IMPORTS),
            GraphEdge(source="b.py", target="a.py", kind=GraphEdgeKind.IMPORTS),
            GraphEdge(source="test_a.py", target="a.py", kind=GraphEdgeKind.TESTS),
        ],
    )
    order = compute_reading_order(graph)
    assert set(order) == {"a.py", "b.py", "test_a.py"}
    # Test file must appear after core files
    assert order.index("test_a.py") > order.index("a.py")
    assert order.index("test_a.py") > order.index("b.py")


def test_risk_radar_breaking_untested_untouched_caller_and_sensitive(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    repo = make_git_repo("risk-repo")
    repo.write(
        "src/pricing.py",
        """def calculate_total(amount: float) -> float:
    return amount * 1.1
""",
    )
    repo.write(
        "src/checkout.py",
        """from src.pricing import calculate_total

def checkout_order(amount: float) -> float:
    return calculate_total(amount)
""",
    )
    repo.write(
        "src/billing_cron.py",
        """from src.pricing import calculate_total

def run_nightly() -> float:
    return calculate_total(99.0)
""",
    )
    repo.write(
        "tests/test_checkout.py",
        """from src.checkout import checkout_order

def test_checkout() -> None:
    assert checkout_order(10.0) > 0
""",
    )
    repo.commit_all("initial commit")

    repo.checkout_new("feat/tax-flag")
    # Breaking signature change on `calculate_total` + dangerous eval() + NO test for pricing.py!
    # Also `billing_cron.py` is UNTOUCHED outside the diff!
    repo.write(
        "src/pricing.py",
        """def calculate_total(amount: float, tax_rate: float) -> float:
    expr = f"{amount} * {tax_rate}"
    return float(eval(expr))
""",
    )
    repo.write(
        "src/checkout.py",
        """from src.pricing import calculate_total

def checkout_order(amount: float) -> float:
    return calculate_total(amount, 1.2)
""",
    )
    repo.write(
        "tests/test_checkout.py",
        """from src.checkout import checkout_order

def test_checkout() -> None:
    assert checkout_order(10.0) == 12.0
""",
    )
    repo.commit_all("feat: add tax_rate parameter")

    _, story = run_pipeline(repo.root, diff_spec="main..HEAD", no_llm=True)

    # 1. Verify untouched caller `src/billing_cron.py` was surfaced outside the diff
    ext_nodes = [n for n in story.graph.nodes if not n.is_in_diff]
    assert any(n.file_path == "src/billing_cron.py" for n in ext_nodes)

    # 2. Verify dependency reading order: pricing.py -> checkout.py -> test_checkout.py
    order = story.graph.reading_order
    assert order.index("src/pricing.py") < order.index("src/checkout.py")
    assert order.index("src/checkout.py") < order.index("tests/test_checkout.py")

    # 3. Verify Risk Radar findings
    categories = {r.category for r in story.risks}
    assert RiskCategory.BREAKING_SIGNATURE in categories
    assert RiskCategory.UNTESTED_SYMBOL in categories
    assert RiskCategory.SENSITIVE_PATTERN in categories

    # `src/checkout.py` HAS `tests/test_checkout.py` updated -> should NOT be flagged as untested
    untested_paths = {r.file_path for r in story.risks if r.category == RiskCategory.UNTESTED_SYMBOL}
    assert "src/pricing.py" in untested_paths
    assert "src/checkout.py" not in untested_paths

    # Pricing node should carry HIGH risk level
    pricing_node = next(n for n in story.graph.nodes if n.file_path == "src/pricing.py")
    assert pricing_node.risk_level == RiskSeverity.HIGH

    # Parallel edges between the same (source, target) pair must be merged into a single clean edge
    pairs = [(e.source, e.target) for e in story.graph.edges]
    assert len(pairs) == len(set(pairs))

    # AST backend metadata is populated transparently
    assert "python-stdlib-ast" in story.grounding.ast_backends


def test_external_caller_rejects_unrelated_same_name_method(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify `_find_external_callers` requires module/class context and avoids same-name false positives."""
    repo = make_git_repo("no-false-positive-repo")
    repo.write(
        "src/mcp/McpSchemaConverter.java",
        """package com.demo.mcp;

public class McpSchemaConverter {
    public String convert(String raw) {
        return raw;
    }
}
""",
    )
    # Real untouched caller: imports/references McpSchemaConverter
    repo.write(
        "src/mcp/RealBridge.java",
        """package com.demo.mcp;

import com.demo.mcp.McpSchemaConverter;

public class RealBridge {
    public String run(String x) {
        return new McpSchemaConverter().convert(x);
    }
}
""",
    )
    # Unrelated file with a same-name `convert` method (MUST NOT be flagged!)
    repo.write(
        "src/media/ImageConverter.java",
        """package com.demo.media;

public class ImageConverter {
    public byte[] convert(byte[] raw) {
        return raw;
    }
}
""",
    )
    repo.commit_all("init")

    repo.checkout_new("feat/strict")
    repo.write(
        "src/mcp/McpSchemaConverter.java",
        """package com.demo.mcp;

public class McpSchemaConverter {
    public String convert(String raw, boolean strict) {
        return strict ? raw.trim() : raw;
    }
}
""",
    )
    repo.commit_all("feat: breaking signature on convert")

    _, story = run_pipeline(repo.root, diff_spec="main..HEAD", no_llm=True)
    ext_paths = {n.file_path for n in story.graph.nodes if not n.is_in_diff}
    assert "src/mcp/RealBridge.java" in ext_paths
    assert "src/media/ImageConverter.java" not in ext_paths


def test_risk_radar_localizes_chinese_titles_and_descriptions(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify Risk Radar emits localized Chinese alerts when `lang='zh'`."""
    repo = make_git_repo("zh-risk-repo")
    repo.write(
        "src/eval_service.py",
        """def evaluate(expr: str) -> str:
    return expr.strip()
""",
    )
    repo.commit_all("init")

    repo.checkout_new("feat/zh-risks")
    repo.write(
        "src/eval_service.py",
        """def evaluate(expr: str, strict: bool) -> str:
    return str(eval(expr))
""",
    )
    repo.commit_all("feat: breaking signature and eval")

    _, story = run_pipeline(repo.root, diff_spec="main..HEAD", lang="zh", no_llm=True)
    titles = [r.title for r in story.risks]
    descs = [r.description for r in story.risks]

    assert any("破坏性 API 变更" in t for t in titles)
    assert any("公开逻辑改动缺少对应单测" in t for t in titles)
    assert any("动态代码执行" in t for t in titles)
    for leaked_en in ("Breaking API change", "Modified public logic", "Dynamic code execution"):
        assert all(leaked_en not in t for t in titles)
        assert all(leaked_en not in d for d in descs)


def test_external_caller_records_call_line_and_ignores_comments(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify external caller detection records exact line numbers and skips comment-only mentions."""
    repo = make_git_repo("ext-line-repo")
    repo.write(
        "src/mcp/McpSchemaConverter.java",
        """package com.demo.mcp;

public class McpSchemaConverter {
    public String convertSchema(String raw) {
        return raw;
    }
}
""",
    )
    repo.write(
        "src/mcp/RealBridge.java",
        """package com.demo.mcp;

import com.demo.mcp.McpSchemaConverter;

public class RealBridge {
    public String run(String x) {
        // Line 7 comment
        return new McpSchemaConverter().convertSchema(x);
    }
}
""",
    )
    repo.write(
        "src/mcp/DocsOnly.java",
        """package com.demo.mcp;

public class DocsOnly {
    // Previously referenced McpSchemaConverter.convertSchema(x)
    public void noop() {}
}
""",
    )
    repo.commit_all("init")

    repo.checkout_new("feat/strict-schema")
    repo.write(
        "src/mcp/McpSchemaConverter.java",
        """package com.demo.mcp;

public class McpSchemaConverter {
    public String convertSchema(String raw, boolean strict) {
        return strict ? raw.trim() : raw;
    }
}
""",
    )
    repo.commit_all("feat: breaking convertSchema")

    _, story = run_pipeline(repo.root, diff_spec="main..HEAD", lang="zh", no_llm=True)
    impact_edges = [e for e in story.graph.edges if e.source == "src/mcp/RealBridge.java"]
    assert len(impact_edges) == 1
    assert impact_edges[0].line == 8

    # Comment-only mention must NOT produce a false external node
    ext_paths = {n.file_path for n in story.graph.nodes if not n.is_in_diff}
    assert "src/mcp/RealBridge.java" in ext_paths
    assert "src/mcp/DocsOnly.java" not in ext_paths

    # Risk Radar description should include exact `:8` line reference
    breaking_risk = next(r for r in story.risks if r.category == RiskCategory.BREAKING_SIGNATURE)
    assert "src/mcp/RealBridge.java:8" in breaking_risk.description


def test_disambiguated_node_labels_and_rename_external_caller(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify duplicate basenames get minimal parent-dir labels and renames flag old-path callers."""
    repo = make_git_repo("disambig-rename-repo")
    repo.write("src/auth/index.ts", "export function verifyAuth(t: string): boolean { return Boolean(t); }\n")
    repo.write("src/billing/index.ts", "export function chargeCard(n: number): boolean { return n > 0; }\n")
    repo.write("src/legacy_token.py", "def parse_legacy_token(x: str) -> str:\n    return x\n")
    repo.write("src/consumer.py", "from src.legacy_token import parse_legacy_token\n\nval = parse_legacy_token('a')\n")
    repo.commit_all("init")

    repo.checkout_new("feat/disambig")
    repo.write("src/auth/index.ts", "export function verifyAuth(t: string, strict: boolean): boolean { return Boolean(t) && strict; }\n")
    repo.write("src/billing/index.ts", "export function chargeCard(n: number, currency: string): boolean { return n > 0 && Boolean(currency); }\n")
    # Rename `src/legacy_token.py` -> `src/modern_token.py` while leaving `src/consumer.py` untouched
    (repo.root / "src/legacy_token.py").rename(repo.root / "src/modern_token.py")
    repo.commit_all("refactor: update index files and rename legacy_token")

    _, story = run_pipeline(repo.root, diff_spec="main..HEAD", no_llm=True)
    nodes_by_id = {n.id: n for n in story.graph.nodes}

    assert nodes_by_id["src/auth/index.ts"].label == "auth/index.ts"
    assert nodes_by_id["src/billing/index.ts"].label == "billing/index.ts"
    assert nodes_by_id["src/modern_token.py"].change_type.value == "renamed"
    assert nodes_by_id["src/modern_token.py"].old_path == "src/legacy_token.py"
    assert "src/consumer.py" in nodes_by_id
    assert nodes_by_id["src/consumer.py"].is_in_diff is False


def test_large_pr_splits_steps_by_module_directory(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify >6 core files spanning multiple module directories split into module-scoped steps."""
    repo = make_git_repo("module-split-repo")
    for mod in ("auth", "billing"):
        for i in range(4):
            repo.write(f"src/{mod}/svc_{i}.py", f"def fn_{mod}_{i}() -> int:\n    return {i}\n")
    repo.commit_all("init")

    repo.checkout_new("feat/multi-mod")
    for mod in ("auth", "billing"):
        for i in range(4):
            repo.write(f"src/{mod}/svc_{i}.py", f"def fn_{mod}_{i}() -> int:\n    return {i + 10}\n")
    repo.commit_all("feat: update auth and billing services")

    _, story = run_pipeline(repo.root, diff_spec="main..HEAD", no_llm=True)
    titles = [s.title for s in story.steps]
    assert len(story.steps) == 2
    assert any("src/auth" in t for t in titles)
    assert any("src/billing" in t for t in titles)


def test_private_method_edit_skips_untested_and_sensitive_skips_comments_catches_tls_sql(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify private-only edits skip UNTESTED_SYMBOL, comments skip sensitive rules, and TLS/SQL trigger HIGH."""
    repo = make_git_repo("risk-precision-repo")
    repo.write(
        "src/Service.java",
        """public class Service {
    public int run(int x) { return helper(x); }
    private int helper(int x) { return x + 1; }
}
""",
    )
    repo.write("src/client.py", "def fetch(url: str) -> str:\n    return url\n")
    repo.commit_all("init")

    repo.checkout_new("feat/risk-check")
    # Only touch `private int helper` + a comment mentioning eval() -> ZERO UNTESTED and ZERO eval alert!
    repo.write(
        "src/Service.java",
        """public class Service {
    public int run(int x) { return helper(x); }
    // Never use eval(x) here
    private int helper(int x) { return x + 2; }
}
""",
    )
    # Real disabled TLS verification + SQL f-string interpolation
    repo.write(
        "src/client.py",
        """def fetch(url: str, uid: str, cur: object) -> str:
    # verify=False in comment should be ignored, real code below should trigger
    requests.get(url, verify=False)
    cur.execute(f"SELECT * FROM users WHERE id = {uid}")
    return url
""",
    )
    repo.commit_all("feat: private tweak and insecure client")

    _, story = run_pipeline(repo.root, diff_spec="main..HEAD", no_llm=True)
    # Private-only edit in Service.java must NOT blame enclosing `public class Service` as untested
    assert not any(
        r.category == RiskCategory.UNTESTED_SYMBOL and r.file_path == "src/Service.java"
        for r in story.risks
    )
    # Comment `// Never use eval(x)` in Service.java must NOT trigger eval alert
    assert not any(
        r.category == RiskCategory.SENSITIVE_PATTERN and r.file_path == "src/Service.java"
        for r in story.risks
    )
    # Real `verify=False` and SQL f-string in client.py MUST trigger HIGH sensitive alerts
    client_sens = [
        r.title for r in story.risks if r.category == RiskCategory.SENSITIVE_PATTERN and r.file_path == "src/client.py"
    ]
    assert any("TLS" in t for t in client_sens)
    assert any("SQL" in t for t in client_sens)


def test_monorepo_language_isolation_and_flat_dir_step_chunking(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify cross-language same-name symbols do not link and >8 flat-dir files chunk cleanly."""
    repo = make_git_repo("mono-chunk-repo")
    repo.write("src/backend.py", "def parse_shared_token(x: str) -> str:\n    return x\n")
    repo.write("src/frontend.ts", "export function runUi(): void { parse_shared_token('a'); }\n")
    for i in range(10):
        repo.write(f"src/worker_{i:02d}.py", f"def work_{i:02d}() -> int:\n    return {i}\n")
    repo.commit_all("init")

    repo.checkout_new("feat/mono")
    repo.write("src/backend.py", "def parse_shared_token(x: str) -> str:\n    return x.strip()\n")
    repo.write("src/frontend.ts", "export function runUi(): void { parse_shared_token('b'); }\n")
    for i in range(10):
        repo.write(f"src/worker_{i:02d}.py", f"def work_{i:02d}() -> int:\n    return {i + 1}\n")
    repo.commit_all("feat: mono updates")

    _, story = run_pipeline(repo.root, diff_spec="main..HEAD", no_llm=True)
    # Zero cross-language phantom edge between TS and Python
    assert not any(
        (e.source == "src/frontend.ts" and e.target == "src/backend.py")
        or (e.source == "src/backend.py" and e.target == "src/frontend.ts")
        for e in story.graph.edges
    )
    # 12 flat `src/` core files must chunk into >= 2 digestible steps (`Part 1/2`, `Part 2/2`)
    assert len(story.steps) >= 2
    assert any("Part 1/2" in s.title for s in story.steps)
    assert any("Part 2/2" in s.title for s in story.steps)


def test_python_and_ts_relative_import_isolation() -> None:
    """Verify relative Python & TS imports resolve strictly to sibling/parent packages, never unrelated packages."""
    from diffstory.graph.builder import _import_matches_target

    # Python `from ..utils import helper` in `pkg_a/sub/caller.py` -> ONLY `pkg_a/utils.py`, NOT `pkg_b/utils.py`
    assert _import_matches_target("..utils", "pkg_a/sub/caller.py", "pkg_a/utils.py") is True
    assert _import_matches_target("..utils.helper", "pkg_a/sub/caller.py", "pkg_a/utils.py") is True
    assert _import_matches_target("..utils", "pkg_a/sub/caller.py", "pkg_b/utils.py") is False
    assert _import_matches_target(".local_mod", "pkg_a/sub/caller.py", "pkg_a/sub/local_mod.py") is True
    assert _import_matches_target(".local_mod", "pkg_a/sub/caller.py", "pkg_b/sub/local_mod.py") is False
    assert _import_matches_target(".", "pkg_a/sub/caller.py", "pkg_a/sub/__init__.py") is True

    # TS ESM `./utils.js` in `packages/a/app.ts` -> ONLY `packages/a/utils.ts`, NOT `packages/b/utils.ts`
    assert _import_matches_target("./utils.js", "packages/a/app.ts", "packages/a/utils.ts") is True
    assert _import_matches_target("./utils.js", "packages/a/app.ts", "packages/b/utils.ts") is False


def test_pr_missing_head_ref_skips_local_grep_and_deleted_file_preserves_old_line_range(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify missing PR `head_ref=None` skips local worktree grep and deleted files show real line spans."""
    from diffstory.git.runner import GitRunner
    from diffstory.graph.builder import _find_external_callers
    from diffstory.graph.ordering import _trim_patch
    from diffstory.models import (
        ChangeType,
        DiffBundle,
        DiffHunk,
        FileDiff,
        SymbolChange,
        SymbolChangeKind,
        SymbolKind,
    )

    repo = make_git_repo("pr-none-ref-repo")
    repo.write("src/legacy.py", "\n".join(f"line_{i} = {i}" for i in range(1, 46)) + "\n")
    repo.write("src/caller.py", "from src.legacy import deleted_api\ndeleted_api()\n")
    repo.commit_all("init")

    git = GitRunner(repo.root)
    assert git.grep_files(None, ["deleted_api"]) is None

    fdiff_del = FileDiff(
        path="src/legacy.py",
        change_type=ChangeType.DELETED,
        language="python",
        deletions=45,
        hunks=[DiffHunk(old_start=1, old_count=45, new_start=0, new_count=0)],
        patch_text="@@ -1,45 +0,0 @@\n-line_1 = 1\n",
    )
    bundle = DiffBundle(
        repo_root=str(repo.root),
        repo_name="pr-none-ref-repo",
        diff_spec="PR #99",
        base_ref=None,
        head_ref=None,
        files=[fdiff_del],
    )
    sym_changes = {
        "src/legacy.py": [
            SymbolChange(
                file_path="src/legacy.py",
                name="deleted_api",
                qualified_name="deleted_api",
                kind=SymbolKind.FUNCTION,
                change_kind=SymbolChangeKind.DELETED,
                is_breaking=True,
                start_line=1,
                end_line=2,
            )
        ]
    }
    assert _find_external_callers(bundle, git, sym_changes, {"src/legacy.py"}) == []

    start_ln, end_ln, _, _ = _trim_patch(fdiff_del)
    assert (start_ln, end_ln) == (1, 45)


def test_test_stem_language_isolation_step_symbol_counts_and_active_only_totals(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify cross-language/config test stems don't link, step counts aren't capped at 5, and noise churn is excluded."""
    repo = make_git_repo("stem-stats-repo")
    repo.write(
        "backend/user.py",
        "\n".join(f"def op_{i}() -> int:\n    return {i}\n" for i in range(7)),
    )
    repo.write("frontend/user.test.ts", "test('ui', () => {});\n")
    repo.write("config.yaml", "timeout: 5\n")
    repo.write("tests/test_config.py", "def test_cfg() -> None:\n    assert True\n")
    repo.write("package-lock.json", '{"v": 1}\n')
    repo.commit_all("init")

    repo.checkout_new("feat/stats-check")
    repo.write(
        "backend/user.py",
        "\n".join(f"def op_{i}() -> int:\n    return {i + 10}\n" for i in range(7)),
    )
    repo.write("frontend/user.test.ts", "test('ui', () => { expect(1).toBe(1); });\n")
    repo.write("config.yaml", "timeout: 10\n")
    repo.write("tests/test_config.py", "def test_cfg() -> None:\n    assert 1 == 1\n")
    repo.write("package-lock.json", "\n".join(f'"k{i}": {i},' for i in range(120)) + "\n")
    repo.commit_all("feat: update user, config, and huge lockfile")

    _, story = run_pipeline(repo.root, diff_spec="main..HEAD", no_llm=True)

    # Cross-language TS test must NOT link to Python `backend/user.py`, and Python test must NOT link to `config.yaml`
    assert not any(
        e.source == "frontend/user.test.ts" and e.target == "backend/user.py" for e in story.graph.edges
    )
    assert not any(
        e.source == "tests/test_config.py" and e.target == "config.yaml" for e in story.graph.edges
    )
    # Because `frontend/user.test.ts` did not falsely cover `backend/user.py`, UNTESTED alert MUST fire
    assert any(
        r.category == RiskCategory.UNTESTED_SYMBOL and r.file_path == "backend/user.py" for r in story.risks
    )

    # Step summary for `backend/user.py` must show true count `7`, NOT capped at 5
    user_step = next(st for st in story.steps if "backend/user.py" in st.files)
    assert "7 AST-verified symbol change(s)" in user_step.summary

    # Active additions must exclude the 120-line collapsed package-lock.json
    assert story.stats["additions"] < 50
    assert story.stats["total_additions"] >= 120


def test_production_outage_risk_radar_routes_migrations_and_env_vars(
    make_git_repo: Callable[[str], TempGitRepo],
) -> None:
    """Verify v0.3.0 Risk Radar catches API route removals, destructive SQL DDL, and required env vars cleanly."""
    repo = make_git_repo("outage-radar-repo")
    repo.write(
        "src/routes.py",
        """class App:
    def get(self, path: str):
        return lambda fn: fn
    def post(self, path: str):
        return lambda fn: fn

app = App()

@app.get("/api/v1/orders")
def list_orders() -> list[str]:
    return []
""",
    )
    repo.write(
        "src/config.ts",
        "export const fallback = process.env.EXISTING_KEY;\n",
    )
    repo.commit_all("init")

    repo.checkout_new("feat/outage-checks")
    # 1. Remove `/api/v1/orders` (HIGH) and add `/api/v2/orders` (should NOT alert) + add hard `os.environ["STRIPE_KEY"]` (MEDIUM)
    repo.write(
        "src/routes.py",
        """import os

class App:
    def get(self, path: str):
        return lambda fn: fn
    def post(self, path: str):
        return lambda fn: fn

app = App()

@app.get("/api/v2/orders")
def list_orders() -> list[str]:
    secret = os.environ["STRIPE_WEBHOOK_SECRET"]
    return [secret]

@app.post("/api/v2/orders/new")
def create_order() -> dict[str, bool]:
    return {"created": True}
""",
    )
    # 2. Unguarded `process.env.REQUIRED_SIGNING_KEY` triggers MEDIUM; guarded `||` / `??` MUST NOT trigger
    repo.write(
        "src/config.ts",
        """export const fallback = process.env.EXISTING_KEY;
export const requiredKey = process.env.REQUIRED_SIGNING_KEY;
export const safeOr = process.env.OPTIONAL_OR_KEY || "default";
export const safeNullish = process.env.OPTIONAL_NULLISH_KEY ?? "default";
""",
    )
    # 3. SQL migration: commented `-- DROP TABLE` skipped; real DROP COLUMN & NOT NULL without DEFAULT trigger HIGH
    repo.write(
        "migrations/002_alter_users.sql",
        """-- DROP TABLE commented_out_only;
ALTER TABLE users DROP COLUMN legacy_flag;
ALTER TABLE users ADD COLUMN org_id BIGINT NOT NULL;
""",
    )
    # 4. Safe migration with DEFAULT MUST NOT trigger
    repo.write(
        "migrations/003_safe_column.sql",
        """-- Safe additive column
ALTER TABLE users ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT TRUE;
""",
    )
    repo.commit_all("feat: v2 orders, required env vars, and SQL migrations")

    _, story_en = run_pipeline(repo.root, diff_spec="main..HEAD", lang="en", no_llm=True)

    # API route contract change: ONLY removed `/api/v1/orders`, NOT newly added `/api/v2/orders/new`
    route_risks = [r for r in story_en.risks if r.category == RiskCategory.API_ROUTE_CHANGE]
    assert len(route_risks) == 1
    assert route_risks[0].severity == RiskSeverity.HIGH
    assert route_risks[0].symbol_name == "/api/v1/orders"

    # Destructive migrations: 2 HIGH alerts in `002_alter_users.sql`, 0 in `003_safe_column.sql`
    mig_risks = [r for r in story_en.risks if r.category == RiskCategory.DESTRUCTIVE_MIGRATION]
    assert len(mig_risks) == 2
    assert all(r.file_path == "migrations/002_alter_users.sql" and r.severity == RiskSeverity.HIGH for r in mig_risks)
    assert any("DROP DDL" in r.title for r in mig_risks)
    assert any("NOT NULL" in r.title for r in mig_risks)

    # Required env vars: catches STRIPE_WEBHOOK_SECRET & REQUIRED_SIGNING_KEY; ignores OPTIONAL_* and EXISTING_KEY
    env_names = {r.symbol_name for r in story_en.risks if r.category == RiskCategory.ENV_VAR_CONTRACT}
    assert env_names == {"STRIPE_WEBHOOK_SECRET", "REQUIRED_SIGNING_KEY"}

    # Chinese localization parity for all 3 new risk categories
    _, story_zh = run_pipeline(repo.root, diff_spec="main..HEAD", lang="zh", no_llm=True)
    zh_titles = [r.title for r in story_zh.risks]
    assert any("API 路由契约变更" in t for t in zh_titles)
    assert any("破坏性数据库 DROP 变更" in t for t in zh_titles)
    assert any("新增 NOT NULL 列但缺少 DEFAULT 默认值" in t for t in zh_titles)
    assert any("新增必填环境变量" in t for t in zh_titles)
