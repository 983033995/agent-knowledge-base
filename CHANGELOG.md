# Changelog

## 0.8.0 — 2026-11-23

- 检索引擎升级为独立 SQLite FTS5 增量索引（`search-index.sqlite3`）+ 中英混合/标识符分词与跨语概念扩展；热点路径移除全库重复脱敏、`resolve_note_reference` 路径查询 O(1) 短路、`iter_notes` 改用 `os.walk` 目录剪枝，并将溯源与同步校验延后到候选集命中后。
- `note_neighbors` 优先复用缓存链接图，`health_report` 与 `memory_health` 新增 `quick` 快速模式。
- Antigravity 接入为一等公民（`memory_sources` / `lifecycle` / `lifecycle_hook` / `memory_sync` / `validate_lifecycle` 六端契约与 `integrations/antigravity-hooks.json`），支持无工作区 Global Chat 召回与 `scope=user` 自动采集。
- `memory_capture` 与 `akb capture` 补全可选 `scope`、`project_path`、`memory_type`；`memory_search` 返回附加 `project`/`scope`/`type`/`updated`/`evidence_level`；MCP 帧读取增加 2 MiB `Content-Length` 上限保护。
- 后台提炼固定模型切换至 `gpt-6-luna`（保留历史 `source=gemini-distiller` / `managed_by=akb-distiller` 溯源兼容）；新增 `HTTP 429` 有界退避、`Retry-After` 支持、脱敏 HTTP 错误体摘要、写 `distilling` 状态失败防死循环退避、日志 5 MiB 自动轮转，以及 `failure-audit` 的 `current_by_error` 聚合维度。

## Unreleased (merged into 0.8.0)

- 将上游未返回 HTTP 响应即断开连接的错误纳入现有有界退避重试；不重放已隔离的历史输入，也不改变 HTTP 401 的处理。

## 0.7.0 — 2026-10-28

- 提炼响应采用八字段严格校验；发布恢复增加独立计数、隔离和显式恢复路径。
- 新生成知识标记 model-extracted，去掉空维护模板，明确来源复核要求。
- 默认召回排除验收夹具，保留显式读取；启动上下文复用检索结果。
- 增加只读失败账本与知识审计，并通过 CLI/MCP 暴露。
- 增加中文/代码混合离线评测与五来源子进程适配器回执。
- 增加安全配置示例、私有数据构建排除、wheel 入口与最小 CI。
- 保持既有 Vault、SQLite schema、固定模型和现有 Hook 脚本位置兼容。

## 0.6.0 — 历史基线

记录既有 Markdown/SQLite、五端生命周期、同步、版本发布和运维工具。
首个 Git 基线保留该实现；不把源码版本号当作历史公开发行凭证。
