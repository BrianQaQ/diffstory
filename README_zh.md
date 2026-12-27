<h4 align="right"><a href="./README.md">English</a> | <strong>简体中文</strong></h4>

# DiffStory

[![CI](https://github.com/BrianQaQ/diffstory/actions/workflows/ci.yml/badge.svg)](https://github.com/BrianQaQ/diffstory/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/diffstory-cli.svg)](https://pypi.org/project/diffstory-cli/)
[![Live Demo](https://img.shields.io/badge/demo-在线交互体验-30a46c.svg)](https://brianqaq.github.io/diffstory/)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-Apache%202.0-green.svg)](./LICENSE)
[![MCP Ready](https://img.shields.io/badge/MCP-diffstory%20mcp-a78bfa.svg)](#ai-编程助手-mcp-server)

**别再按字母顺序硬啃 AI 写的 30 个文件 PR 了。**  
DiffStory 将任意 Git Diff 或 Pull Request 转化为**零幻觉的交互式变更影响图 + 分步阅读故事**，内置确定性 AST 静态分析、零命令本地 GUI（`diffstory ui` + 自动热监听 + 模块聚类图），以及面向 AI 编程助手的标准 **MCP Server**（`diffstory mcp`）。

> **[立即打开在线交互式 Demo →](https://brianqaq.github.io/diffstory/)** *（零安装，直接在浏览器里拖拽影响图、切换「仅看高危」、对比分栏 Diff 并查看未修改调用方）*

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/preview-zh-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="./docs/preview-zh-light.png" />
    <img alt="DiffStory 中文交互式审查工作台预览：包含 AST 变更影响图、破坏性签名对比、未修改外部调用方定位与风险雷达" src="./docs/preview-zh-dark.png" width="100%" />
  </picture>
</p>

---

## 核心特性

1. **静态分析打底，拒绝 LLM 幻觉**：所有文件节点、依赖边、破坏性签名/装饰器/数据字段变更、精确行号与受影响的未修改调用方均由 Git + AST 确定性算出；启用 LLM 时，内置 **Grounding Validator** 会自动剔除模型编造的文件/符号、跨步骤去重并兜底保证 100% 变更覆盖。
2. **隐私优先，默认 100% 离线运行**：即使环境变量中存在 `OPENAI_API_KEY` 也不会静默外发代码（需显式传入 `--llm` / `--provider` 才启用 AI）；底层采用 `git cat-file --batch` 与 `git grep` 批处理，常规 PR 亚秒级完成。
3. **零命令本地 GUI 工作台（`diffstory ui`）+ 离线单文件 HTML + PR 评论 Markdown**：
   - **零命令交互式本地 GUI（`diffstory ui` / `diffstory-ui`）**：清爽的三级菜单分层架构（单行全局顶栏 + 左侧紧凑概览大纲 + 局部引导步进栏与下拉收拢菜单），支持可视化文件夹选择本地仓库、分支/提交/暂存区/工作区/PR 一键切换、一键重新分析、图形化引擎与规则设置（支持 LLM 连通性测试与一键保存 `.diffstory.yml`）、审查结论生成器（Approve / Request Changes）及一键发布 GitHub PR 评论；
   - **零依赖离线单文件 HTML**：可从 GUI 一键下载或 CLI 生成，内置正交连线交互式 SVG 影响图（SVG / 2x PNG 导出）、Unified/Split 词级 Diff、「仅看高危」全视图联动、**一键跳转本地 IDE 精确行号**（VS Code / Cursor / IntelliJ IDEA / Zed）、`⌘K` 命令面板、`Shift+F` Diff 搜索跳转、Scroll-Spy、本地批注导出与内容指纹进度保存；
   - **GitHub PR 评论区 Markdown**（`--format markdown` / `--also-markdown`）：与 HTML 方向统一的 Mermaid 影响图 + 精确调用行号的风险雷达 + 推荐阅读顺序表 + 可折叠审查清单；支持 `--fail-on high/medium/low` 作为 CI 质量门禁。

支持语言：**Python、Java、TypeScript、JavaScript、C++、Go**。

---

## 快速开始

```bash
# 从 PyPI 安装（安装后直接使用 `diffstory` / `diffstory-ui` / `diffstory-mcp` 命令）
pip install diffstory-cli

# 或用 uvx 零安装直接打开本地 GUI
uvx --from diffstory-cli diffstory ui

# 可选：启用原生 tree-sitter 语法包
pip install "diffstory-cli[treesitter]"

# 或从 GitHub 最新版安装
pip install "git+https://github.com/BrianQaQ/diffstory.git"
```

在任意 Git 仓库中运行：

```bash
# 0. 启动零命令本地 GUI 工作台（支持可视化选仓库/分支/PR、保存自动热监听与大 PR 模块聚类）
diffstory ui --lang zh

# 1. 默认纯静态离线模式生成单文件 HTML 并打开浏览器
diffstory --lang zh --open

# 2. 审查最近一次提交或指定分支/提交区间
diffstory --commit HEAD --lang zh
diffstory main..HEAD --lang zh

# 3. 提交前检查暂存区改动
diffstory --staged --lang zh

# 4. 单次分析同时生成 HTML + PR 评论 Markdown，并启用高危风险门禁
diffstory main..HEAD --lang zh --format html -o diffstory-report.html \
  --also-markdown pr-review.md --fail-on high

# 5. 显式启用本地 Ollama（隐私可控）或 OpenAI 兼容端点增强自然语言导览
diffstory --llm --provider ollama --model qwen2.5-coder:14b --lang zh
```

---

## AI 编程助手 MCP Server

让 **Claude Code**、**Cursor**、**Windsurf** 或 **Antigravity** 在提交 PR 前自动调用 DiffStory 做静态 AST 护栏自检——提前抓出破坏性签名变更、漏改的外部调用方、被删改的 API 路由、破坏性 SQL 迁移、无默认值环境变量与缺失单测：

```bash
# Claude Code 一行接入
claude mcp add diffstory -- diffstory mcp
```

或在 Cursor / Windsurf / Antigravity 的 `mcp.json` 中添加：

```json
{
  "mcpServers": {
    "diffstory": {
      "command": "diffstory",
      "args": ["mcp"]
    }
  }
}
```

内置 4 个 MCP 工具：`diffstory_analyze_diff`、`diffstory_check_risks`、`diffstory_get_impact_graph`、`diffstory_generate_report`。

---

## GitHub Action（PR 自动更新评论 + HTML 产物 + 风险门禁）

在仓库新建 `.github/workflows/diffstory.yml`，每次 PR 提交都会单次分析同步更新同一条评论（不刷屏、浅克隆兜底、自动适配 65KB 评论限制）并上传离线交互式 HTML 报告：

```yaml
name: DiffStory PR Review Map
on:
  pull_request:
    types: [opened, synchronize, reopened]

permissions:
  contents: read
  pull-requests: write

jobs:
  review-map:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: BrianQaQ/diffstory@main
        with:
          no-llm: "true"
          lang: "zh"
          fail-on: ""   # 可选："high" 或 "medium" 触发 CI 门禁阻断
```

---

## 本地测试与代码规范

```bash
pytest
ruff check src tests
mypy src
```

## 开源协议

Apache License 2.0，详见 [LICENSE](./LICENSE)。
