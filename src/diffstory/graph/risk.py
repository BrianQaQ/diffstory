"""Deterministic Risk Radar engine for DiffStory."""

from __future__ import annotations

import re

from diffstory.config import RiskRulesConfig
from diffstory.models import (
    DiffBundle,
    GraphEdgeKind,
    GraphNodeKind,
    ImpactGraph,
    RiskCategory,
    RiskItem,
    RiskSeverity,
    SymbolChange,
    SymbolChangeKind,
    SymbolKind,
    Visibility,
)

_SENSITIVE_RULES: tuple[tuple[str, str, re.Pattern[str], RiskSeverity, str, str], ...] = (
    (
        "Dynamic code execution",
        "存在动态代码执行风险",
        re.compile(r"\b(eval|exec)\s*\("),
        RiskSeverity.HIGH,
        "Added dynamic `eval`/`exec` call which may create code injection risk if fed untrusted input.",
        "新增了 `eval`/`exec` 动态执行调用，若输入未严格校验可能引发代码注入漏洞。",
    ),
    (
        "Shell injection surface",
        "存在 Shell 命令注入面",
        re.compile(r"shell\s*=\s*True|Runtime\.getRuntime\(\)\.exec\s*\("),
        RiskSeverity.HIGH,
        "Added shell execution surface (`shell=True` or `Runtime.exec`); verify input sanitization.",
        "新增了 Shell 命令执行调用（`shell=True` 或 `Runtime.exec`），请核对参数转义与输入校验。",
    ),
    (
        "Disabled TLS verification",
        "禁用了 TLS 证书校验",
        re.compile(
            r"\bverify\s*=\s*False\b|InsecureSkipVerify\s*:\s*true|NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*['\"]?0"
        ),
        RiskSeverity.HIGH,
        "Disabled TLS/SSL certificate verification; exposes traffic to man-in-the-middle attacks.",
        "新增代码禁用了 TLS/SSL 证书校验，可能导致中间人攻击风险，请勿在生产路径关闭。",
    ),
    (
        "Hardcoded private key",
        "疑似硬编码私钥内容",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
        RiskSeverity.HIGH,
        "Added line contains a PEM private key header; never commit private keys to source control.",
        "新增代码包含 PEM 私钥头部标识，请确认未误将私钥提交到代码仓库。",
    ),
    (
        "Potential SQL string interpolation",
        "疑似 SQL 字符串拼接注入",
        re.compile(
            r"""(?:execute|query|raw)\s*\(\s*(?:f["']\s*(?:SELECT|INSERT|UPDATE|DELETE)\b|["']\s*(?:SELECT|INSERT|UPDATE|DELETE)\b[^"']*["']\s*\+)""",
            re.IGNORECASE,
        ),
        RiskSeverity.HIGH,
        "Detected SQL query built via f-string or string concatenation; prefer parameterized queries.",
        "检测到通过 f-string 或 `+` 拼接构造 SQL 查询，建议改用参数化查询防止 SQL 注入。",
    ),
    (
        "Raw DOM HTML injection",
        "存在原生 HTML 注入面",
        re.compile(r"dangerouslySetInnerHTML|\.innerHTML\s*="),
        RiskSeverity.MEDIUM,
        "Added raw HTML assignment; ensure user-controlled values are strictly escaped.",
        "新增了原始 HTML 注入点（`innerHTML`/`dangerouslySetInnerHTML`），请确认内容已做严格转义。",
    ),
    (
        "Potential hardcoded secret",
        "疑似硬编码密钥或令牌",
        re.compile(r"""(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})"""),
        RiskSeverity.HIGH,
        "Added line matches a known API token or cloud credential format.",
        "新增代码行命中了常见 API Key 或云凭据格式，请确认未误提交敏感密钥。",
    ),
)

_NON_CODE_SENSITIVE_LANGS = frozenset({"markdown", "text"})


def _strip_inline_comment(line: str, language: str | None) -> str:
    """Strip comments from a single added line before security regex checks to prevent comment false positives."""
    lang = (language or "").lower()
    stripped = line.lstrip()
    if lang in ("python", "shell", "yaml", "toml", "ruby"):
        if stripped.startswith("#"):
            return ""
        # Strip trailing `# ...` outside quotes
        quote: str | None = None
        for idx, ch in enumerate(line):
            if quote:
                if ch == quote and (idx == 0 or line[idx - 1] != "\\"):
                    quote = None
            elif ch in ('"', "'"):
                quote = ch
            elif ch == "#":
                return line[:idx]
        return line

    if stripped.startswith(("//", "/*", "*")):
        return ""
    # Strip trailing `// ...` outside quotes
    quote = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == quote and (i == 0 or line[i - 1] != "\\"):
                quote = None
        elif ch in ('"', "'", "`"):
            quote = ch
        elif ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
            return line[:i]
        i += 1
    return line

_SEVERITY_RANK: dict[RiskSeverity, int] = {
    RiskSeverity.HIGH: 3,
    RiskSeverity.MEDIUM: 2,
    RiskSeverity.LOW: 1,
    RiskSeverity.INFO: 0,
}


def _max_severity(a: RiskSeverity | None, b: RiskSeverity) -> RiskSeverity:
    if a is None:
        return b
    return a if _SEVERITY_RANK[a] >= _SEVERITY_RANK[b] else b


def analyze_risks(
    bundle: DiffBundle,
    graph: ImpactGraph,
    symbol_changes: dict[str, list[SymbolChange]],
    rules: RiskRulesConfig | None = None,
    *,
    lang: str = "en",
) -> list[RiskItem]:
    """Evaluate deterministic static risk rules and annotate nodes in `graph`."""
    cfg = rules or RiskRulesConfig()
    is_zh = lang.lower().startswith("zh")
    risks: list[RiskItem] = []
    counter = 0

    def next_id() -> str:
        nonlocal counter
        counter += 1
        return f"R{counter}"

    tested_files: set[str] = set()
    for edge in graph.edges:
        if edge.kind == GraphEdgeKind.TESTS:
            tested_files.add(edge.target)

    dependents_by_file: dict[str, list[str]] = {}
    untouched_dependents_by_file: dict[str, list[str]] = {}
    nodes_by_id = {n.id: n for n in graph.nodes}
    for edge in graph.edges:
        if edge.kind == GraphEdgeKind.TESTS:
            continue
        dependents_by_file.setdefault(edge.target, []).append(edge.source)
        src_node = nodes_by_id.get(edge.source)
        if src_node is not None and not src_node.is_in_diff:
            loc_ref = f"{edge.source}:{edge.line}" if edge.line else edge.source
            untouched_dependents_by_file.setdefault(edge.target, []).append(loc_ref)

    # 1. Breaking signature / deleted public API risks
    for path, changes in symbol_changes.items():
        for ch in changes:
            if ch.is_breaking:
                untouched = untouched_dependents_by_file.get(path, [])
                if is_zh:
                    extra = (
                        f" 可能影响本次未修改的外部调用方：{', '.join(untouched[:3])}。"
                        if untouched
                        else ""
                    )
                    title = f"破坏性 API 变更：`{ch.qualified_name}`"
                    desc = f"{ch.detail}。{extra}"
                else:
                    extra = (
                        f" Potentially affects untouched caller(s): {', '.join(untouched[:3])}."
                        if untouched
                        else ""
                    )
                    title = f"Breaking API change: `{ch.qualified_name}`"
                    desc = f"{ch.detail}.{extra}"
                risks.append(
                    RiskItem(
                        id=next_id(),
                        severity=RiskSeverity.HIGH,
                        category=RiskCategory.BREAKING_SIGNATURE,
                        title=title,
                        description=desc,
                        file_path=path,
                        symbol_name=ch.qualified_name,
                        line=ch.start_line,
                    )
                )

    # 2. Untested modified/added public symbols
    if cfg.warn_untested_public_api:
        for fdiff in bundle.active_files:
            if fdiff.is_test:
                continue
            node = nodes_by_id.get(fdiff.path)
            if node is not None and node.kind == GraphNodeKind.CONFIG:
                continue
            if fdiff.path in tested_files:
                continue
            changes = symbol_changes.get(fdiff.path, [])
            callable_changes = [
                ch for ch in changes if ch.kind in (SymbolKind.FUNCTION, SymbolKind.METHOD)
            ]
            # Avoid blaming an enclosing `public class` when ONLY private/internal methods inside it changed
            if callable_changes:
                public_changes = [
                    ch
                    for ch in changes
                    if ch.visibility in (Visibility.PUBLIC, Visibility.PROTECTED)
                    and (
                        ch.kind in (SymbolKind.FUNCTION, SymbolKind.METHOD)
                        or ch.change_kind in (SymbolChangeKind.ADDED, SymbolChangeKind.SIGNATURE_CHANGED)
                    )
                    and ch.change_kind
                    in (SymbolChangeKind.ADDED, SymbolChangeKind.MODIFIED, SymbolChangeKind.SIGNATURE_CHANGED)
                ]
            else:
                public_changes = [
                    ch
                    for ch in changes
                    if ch.visibility in (Visibility.PUBLIC, Visibility.PROTECTED)
                    and ch.change_kind
                    in (SymbolChangeKind.ADDED, SymbolChangeKind.MODIFIED, SymbolChangeKind.SIGNATURE_CHANGED)
                ]
            if public_changes:
                first = public_changes[0]
                names = ", ".join(f"`{c.qualified_name}`" for c in public_changes[:3])
                if is_zh:
                    more = f"（另含 {len(public_changes) - 3} 处）" if len(public_changes) > 3 else ""
                    title = f"公开逻辑改动缺少对应单测：`{fdiff.path}`"
                    desc = f"修改了 {names}{more}，但本次 Diff 未同步更新关联的单元测试文件。"
                else:
                    more = f" (+{len(public_changes) - 3} more)" if len(public_changes) > 3 else ""
                    title = f"Modified public logic without test diff: `{fdiff.path}`"
                    desc = f"Changed {names}{more}, but no corresponding unit test file was updated in this diff."
                risks.append(
                    RiskItem(
                        id=next_id(),
                        severity=RiskSeverity.MEDIUM,
                        category=RiskCategory.UNTESTED_SYMBOL,
                        title=title,
                        description=desc,
                        file_path=fdiff.path,
                        symbol_name=first.qualified_name,
                        line=first.start_line,
                    )
                )

    # 3. High blast radius
    for path, deps in dependents_by_file.items():
        node = nodes_by_id.get(path)
        if node is None or not node.is_in_diff:
            continue
        unique_deps = list(dict.fromkeys(deps))
        untouched = untouched_dependents_by_file.get(path, [])
        if len(unique_deps) >= cfg.high_blast_radius_threshold or len(untouched) >= 2:
            severity = RiskSeverity.HIGH if untouched else RiskSeverity.MEDIUM
            if is_zh:
                title = f"高影响面文件：`{path}`（被 {len(unique_deps)} 处依赖）"
                desc = (
                    f"共被 {len(unique_deps)} 个文件引用"
                    + (f"，其中包含 {len(untouched)} 个本次未修改的外部文件。" if untouched else "。")
                )
            else:
                title = f"High blast radius: `{path}` ({len(unique_deps)} dependents)"
                desc = (
                    f"Referenced by {len(unique_deps)} file(s)"
                    + (f", including {len(untouched)} untouched file(s) outside this diff." if untouched else ".")
                )
            risks.append(
                RiskItem(
                    id=next_id(),
                    severity=severity,
                    category=RiskCategory.HIGH_BLAST_RADIUS,
                    title=title,
                    description=desc,
                    file_path=path,
                    line=1,
                )
            )

    # 4. Sensitive pattern scan on added non-comment code lines only
    if cfg.warn_sensitive_patterns:
        for fdiff in bundle.active_files:
            if fdiff.is_test or (fdiff.language or "").lower() in _NON_CODE_SENSITIVE_LANGS:
                continue
            seen_rule_in_file: set[str] = set()
            for hunk in fdiff.hunks:
                for line in hunk.lines:
                    if line.kind != "add":
                        continue
                    code_only = _strip_inline_comment(line.content, fdiff.language)
                    if not code_only.strip():
                        continue
                    for rule_en, rule_zh, pattern, sev, desc_en, desc_zh in _SENSITIVE_RULES:
                        if rule_en in seen_rule_in_file:
                            continue
                        if pattern.search(code_only):
                            seen_rule_in_file.add(rule_en)
                            risks.append(
                                RiskItem(
                                    id=next_id(),
                                    severity=sev,
                                    category=RiskCategory.SENSITIVE_PATTERN,
                                    title=f"{rule_zh}：`{fdiff.path}`" if is_zh else f"{rule_en} in `{fdiff.path}`",
                                    description=desc_zh if is_zh else desc_en,
                                    file_path=fdiff.path,
                                    line=line.new_lineno,
                                )
                            )

    # 5. Large single-file diff warning
    for fdiff in bundle.active_files:
        churn = fdiff.additions + fdiff.deletions
        if churn >= cfg.large_change_lines_threshold:
            risks.append(
                RiskItem(
                    id=next_id(),
                    severity=RiskSeverity.LOW,
                    category=RiskCategory.LARGE_CHANGE,
                    title=(
                        f"单文件改动较大：`{fdiff.path}` (+{fdiff.additions}/-{fdiff.deletions})"
                        if is_zh
                        else f"Large diff in `{fdiff.path}` (+{fdiff.additions}/-{fdiff.deletions})"
                    ),
                    description=(
                        "建议重点复核逻辑边界，或考虑拆分为职责更单一的子提交。"
                        if is_zh
                        else "Consider reviewing this file carefully or splitting independent responsibilities."
                    ),
                    file_path=fdiff.path,
                    line=1,
                )
            )

    for risk in risks:
        node = nodes_by_id.get(risk.file_path)
        if node is not None:
            node.risk_level = _max_severity(node.risk_level, risk.severity)

    risks.sort(key=lambda r: (-_SEVERITY_RANK[r.severity], r.file_path, r.line or 0))
    return risks
