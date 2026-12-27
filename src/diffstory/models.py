"""Core Pydantic v2 data contracts shared across all DiffStory pipeline stages."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


class ChangeType(str, Enum):
    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"
    RENAMED = "renamed"


class NoiseReason(str, Enum):
    NONE = "none"
    LOCKFILE = "lockfile"
    GENERATED = "generated"
    BINARY = "binary"
    FORMATTING_ONLY = "formatting_only"
    IGNORED_PATTERN = "ignored_pattern"


class DiffLine(BaseModel):
    kind: str  # "add" | "del" | "context"
    old_lineno: int | None = None
    new_lineno: int | None = None
    content: str = ""


class DiffHunk(BaseModel):
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header: str = ""
    lines: list[DiffLine] = Field(default_factory=list)

    @property
    def new_end(self) -> int:
        return self.new_start + max(self.new_count - 1, 0)

    @property
    def old_end(self) -> int:
        return self.old_start + max(self.old_count - 1, 0)


class FileDiff(BaseModel):
    path: str
    old_path: str | None = None
    change_type: ChangeType = ChangeType.MODIFIED
    language: str | None = None
    is_binary: bool = False
    is_test: bool = False
    is_noise: bool = False
    noise_reason: NoiseReason = NoiseReason.NONE
    additions: int = 0
    deletions: int = 0
    hunks: list[DiffHunk] = Field(default_factory=list)
    patch_text: str = ""


class DiffBundle(BaseModel):
    repo_root: str
    repo_name: str
    diff_spec: str
    base_ref: str | None = None
    head_ref: str | None = None
    commits: list[str] = Field(default_factory=list)
    files: list[FileDiff] = Field(default_factory=list)

    @property
    def total_additions(self) -> int:
        return sum(f.additions for f in self.files)

    @property
    def total_deletions(self) -> int:
        return sum(f.deletions for f in self.files)

    @property
    def active_additions(self) -> int:
        return sum(f.additions for f in self.active_files)

    @property
    def active_deletions(self) -> int:
        return sum(f.deletions for f in self.active_files)

    @property
    def active_files(self) -> list[FileDiff]:
        return [f for f in self.files if not f.is_noise]

    @property
    def noise_files(self) -> list[FileDiff]:
        return [f for f in self.files if f.is_noise]


class SymbolKind(str, Enum):
    CLASS = "class"
    INTERFACE = "interface"
    STRUCT = "struct"
    ENUM = "enum"
    FUNCTION = "function"
    METHOD = "method"
    NAMESPACE = "namespace"
    CONSTANT = "constant"
    MODULE = "module"


class Visibility(str, Enum):
    PUBLIC = "public"
    PROTECTED = "protected"
    PRIVATE = "private"
    INTERNAL = "internal"
    UNKNOWN = "unknown"


class SymbolInfo(BaseModel):
    name: str
    qualified_name: str
    kind: SymbolKind
    visibility: Visibility = Visibility.PUBLIC
    signature: str
    params: list[str] = Field(default_factory=list)
    return_type: str | None = None
    decorators: list[str] = Field(default_factory=list)
    fields: list[str] = Field(default_factory=list)
    start_line: int
    end_line: int
    file_path: str


class FileAnalysis(BaseModel):
    file_path: str
    language: str | None = None
    backend: str = "none"
    imports: list[str] = Field(default_factory=list)
    symbols: list[SymbolInfo] = Field(default_factory=list)
    references: list[str] = Field(default_factory=list)


class SymbolChangeKind(str, Enum):
    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"
    SIGNATURE_CHANGED = "signature_changed"


class SymbolChange(BaseModel):
    file_path: str
    name: str
    qualified_name: str
    kind: SymbolKind
    visibility: Visibility = Visibility.PUBLIC
    change_kind: SymbolChangeKind
    old_signature: str | None = None
    new_signature: str | None = None
    start_line: int = 1
    end_line: int = 1
    is_breaking: bool = False
    detail: str = ""


class RiskSeverity(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class RiskCategory(str, Enum):
    BREAKING_SIGNATURE = "breaking_signature"
    API_ROUTE_CHANGE = "api_route_change"
    DESTRUCTIVE_MIGRATION = "destructive_migration"
    ENV_VAR_CONTRACT = "env_var_contract"
    UNTESTED_SYMBOL = "untested_symbol"
    HIGH_BLAST_RADIUS = "high_blast_radius"
    SENSITIVE_PATTERN = "sensitive_pattern"
    LARGE_CHANGE = "large_change"
    NOISE_COLLAPSED = "noise_collapsed"


class RiskItem(BaseModel):
    id: str
    severity: RiskSeverity
    category: RiskCategory
    title: str
    description: str
    file_path: str
    symbol_name: str | None = None
    line: int | None = None


class GraphNodeKind(str, Enum):
    ENTRY = "entry"
    CORE = "core"
    CALLER = "caller"
    TEST = "test"
    CONFIG = "config"
    NOISE = "noise"


class GraphNode(BaseModel):
    id: str
    label: str
    file_path: str
    change_type: ChangeType = ChangeType.MODIFIED
    old_path: str | None = None
    kind: GraphNodeKind = GraphNodeKind.CORE
    language: str | None = None
    additions: int = 0
    deletions: int = 0
    risk_level: RiskSeverity | None = None
    symbol_changes: list[SymbolChange] = Field(default_factory=list)
    is_in_diff: bool = True
    step_index: int | None = None


class GraphEdgeKind(str, Enum):
    IMPORTS = "imports"
    CALLS = "calls"
    INHERITS = "inherits"
    TESTS = "tests"
    IMPACTS = "impacts"


class GraphEdge(BaseModel):
    source: str
    target: str
    kind: GraphEdgeKind
    label: str = ""
    line: int | None = None


class ImpactGraph(BaseModel):
    nodes: list[GraphNode] = Field(default_factory=list)
    edges: list[GraphEdge] = Field(default_factory=list)
    reading_order: list[str] = Field(default_factory=list)


class WalkthroughSnippet(BaseModel):
    file_path: str
    change_type: ChangeType = ChangeType.MODIFIED
    old_path: str | None = None
    start_line: int = 1
    end_line: int = 1
    symbol_name: str | None = None
    patch: str = ""
    omitted_lines: int = 0


class ReviewStep(BaseModel):
    index: int
    title: str
    summary: str
    why: str = ""
    category: str = "core"
    files: list[str] = Field(default_factory=list)
    symbols: list[str] = Field(default_factory=list)
    review_checkpoints: list[str] = Field(default_factory=list)
    risk_ids: list[str] = Field(default_factory=list)
    snippets: list[WalkthroughSnippet] = Field(default_factory=list)


class GroundingStats(BaseModel):
    mode: str = "static"  # "static" | "llm"
    provider: str | None = None
    model: str | None = None
    ast_backends: list[str] = Field(default_factory=list)
    valid_references: int = 0
    dropped_references: int = 0
    fallback_used: bool = False
    fallback_reason: str | None = None
    elapsed_seconds: float = 0.0


class ReviewStory(BaseModel):
    version: str = "0.3.0"
    repo_name: str
    repo_root: str = ""
    diff_spec: str
    lang: str = "en"
    tldr: str
    stats: dict[str, int] = Field(default_factory=dict)
    graph: ImpactGraph = Field(default_factory=ImpactGraph)
    risks: list[RiskItem] = Field(default_factory=list)
    steps: list[ReviewStep] = Field(default_factory=list)
    noise_files: list[FileDiff] = Field(default_factory=list)
    grounding: GroundingStats = Field(default_factory=GroundingStats)
