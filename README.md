# Agent Knowledge Base

给编程助手一个可查证、可维护的本地知识库。把跨会话值得复用的决策、排障经验和项目约定写进 Markdown；下次开工时，只召回与当前项目和问题相关的内容。

**0.9.0** · macOS / Linux · Python 3.9+ · [运维手册](docs/OPERATIONS.md) · [验证记录](docs/VALIDATION.md) · [更新日志](CHANGELOG.md)

## 它解决什么问题

- **不用在不同助手之间反复复制上下文。** 通过生命周期 Hook 接入 Codex、Qoder、Cursor、WorkBuddy、DeepSeek Harness 和 Antigravity，或通过 MCP 按需查询。
- **知识留在可读文件里。** Markdown 是知识正文的唯一事实源。SQLite 保存队列、版本、来源映射、增量游标和 FTS5 搜索索引，不替代正文。
- **避免把旧结论当成现行规则。** 常规检索默认排除过期和停用版本、会话证据及测试夹具。反馈可影响后续排名，不直接改写笔记。
- **区分模型总结与实测结论。** 可选提炼生成的笔记标记为 `model-extracted`。复用前应核对来源、当前代码和实际回执。

## 快速开始

目前从仓库安装，不通过 PyPI 或 npm 分发。原生 Windows 尚不支持；核心运行时只依赖 Python 标准库。

在仓库目录中执行：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/akb status
.venv/bin/akb --help
```

安装版默认使用 `~/.local/share/agent-knowledge-base`，不会自动连接现有 Obsidian Vault；没有用户提炼配置时，安装入口使用 `distiller.example.json`（`enabled=false`），默认不启用模型提炼。初次运行 `akb status` 只读，不会创建缺失目录。

在已配置的工作区内，可以这样检索和诊断：

```sh
akb search "发布恢复" --project "$PWD"
akb context --project "$PWD" --query "作用域版本"
akb health
akb knowledge-audit
```

如需接入已有 Vault，从 [配置示例](config.example.json) 开始。本机可用 `AKB_CONFIG` 指定配置文件，也可用 `AKB_VAULT` 显式指定正文目录，后者优先。只有主动开启 `auto_discover_obsidian` 且匹配到唯一活动 Vault 时才会自动跟随。[配置优先级和恢复说明](docs/OPERATIONS.md#配置与安装恢复)

## 接入助手

把安装生成的 `akb`、`akb-hook`、`akb-mcp` 放进宿主应用可见的 PATH。示例是配置片段，按需合并，不覆盖已有 Hook；在新会话中验收。

| 要做什么 | 入口 |
| --- | --- |
| 启动时召回、停止或结束时采集 | [Codex Hook 示例](integrations/codex-hooks.json)、[Antigravity Hook 示例](integrations/antigravity-hooks.json)、[Cursor 规则](integrations/cursor-rule.mdc) |
| 查询、读取、诊断或显式写入 | [MCP 配置示例](integrations/mcp.json.example)（stdio） |
| 接入 DeepSeek Harness | [DeepSeek 插件](integrations/deepseek-memory.mjs)；可用 `AKB_PYTHON` 指定解释器 |
| 接入其他已支持的客户端 | [记忆交互约定](integrations/agent-memory-instructions.md)与[各客户端验证记录](docs/VALIDATION.md) |

启动召回不调用模型。索引缺失或待升级时，启动 Hook 跳过全库扫描，并在允许自启动时后台预热。停止和结束事件采集新增的可见对话，剥离思考、工具内容和旧召回块，入队后返回，不等待模型。MCP 的 `memory_sync` 默认预览，显式传入 `apply=true` 才写入。

## 数据与隐私

本地存储不等于所有处理都离线。启用异步提炼后，允许处理的会话内容会发往配置的 OpenAI 兼容端点。使用 [提炼配置示例](distiller.example.json) 前，请先确认端点和允许发送的数据范围。直接运行源码脚本时，如果配置没有 enabled 键，则视为启用；不希望源码方式调用模型时，显式设置 `AKB_DISTILLER_ENABLED=0`。详见[提炼与恢复边界](docs/OPERATIONS.md#提炼与恢复边界)。

不要把凭据、真实本机路径、私人链接、原始会话、Vault、数据库或运行日志提交到 Git，也不要贴到公开的 Issue 或 PR。复现时使用最小的合成样例和脱敏日志。

## 验证与维护

```sh
python3 -B scripts/run_tests.py
python3 -B scripts/retrieval_benchmark.py
python3 -B scripts/retrieval_benchmark.py --split holdout
python3 -B scripts/validate_lifecycle.py
```

[CI](.github/workflows/ci.yml) 在 Ubuntu 和 macOS 上运行隔离测试，检查检索基准、生命周期适配器和分发包；DeepSeek 契约测试使用 Node。合成基准用于检测回归，不代表生产相关率；适配器通过也不等于所有客户端的原生验收。查看[实测和验证边界](docs/VALIDATION.md)及[路线图](docs/ROADMAP.md)。

## 许可

本仓库源码公开可读，但**未授予开源许可**。保留所有权利；使用、复制、修改或分发须经权利人单独授权。详见 [LICENSE](LICENSE)。
