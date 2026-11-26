# Changelog

## [0.9.0] — 2026-11-26

- **Schema 单源对齐、多行 YAML 解析与只读体检**：新增零运行态依赖的 `scripts/akb_schema.py` 统一维护 `PACKAGE_VERSION`、`SOURCES`、夹具类型归一化（含引号内外 Unicode 空白剥离）、`INACTIVE_STATUSES`、`INPUT_CONTEXT_FIELDS` 与 `memory_type` 血统校验；`parse_frontmatter` 支持缩进列表、行内/块内 `#` 注释（保留引号与 URL 锚点）、`|` 字面量与 `>` 折叠多行块；`capture_note` 支持跳过空维护模板，`health_report`（含 `quick` 模式）严格只读、不创建缺失目录或触发旧索引迁移。
- **时效过滤、同源召回防垄断与空查询概览补位**：frontmatter 与 SQLite FTS5 索引支持 `valid_to`（`YYYY-MM-DD` 按当日结束有效、严格晚于该日过期，ISO-8601 时间精确比较，同步升级 `INDEX_SCHEMA_VERSION`），默认检索隐藏已过期笔记、`include_inactive=True` 保留可查，并支持有界多批候选续扫；`lifecycle.recall` 扩大候选池并对非空归一化 `source_session` 去重（同源会话仅保留最高分 1 条）；空查询继续排除普通 `scope: user`，但允许活跃未过期的 `context_role: user-overview` 或 `pinned: true` 用户概览在项目命中不足 `limit` 时最多补位 1 条（摘要上限 900 字符，不挤占已有项目命中）。
- **持久反馈闭环与 MCP `memory_feedback`**：`state_store` 按解析后 Vault 路径命名空间（`feedback:<resolved_vault>`）原子持久化 `helpful`、`outdated`、`irrelevant` 与 `clear` 操作；新增 CLI `akb feedback <note_ref> --vote ...` 与 MCP 第 13 个工具 `memory_feedback`（`SERVER_INFO["version"]` 动态绑定 `PACKAGE_VERSION`），在检索与启动召回中对 `helpful` 加权 `+3`、对标为 `outdated`/`irrelevant` 的模型提炼笔记默认隐藏、对手工笔记降权 `-5` 并附告警标识。
- **生命周期 Hook 冷索引绝缘与 MCP 孤儿看门狗**：`lifecycle_hook` 对标准输入施加 1,048,576 字符上限保护（超限安全降级且不回显载荷），并在 `SessionStart` 注入局部 `AKB_HOOK_FAST_RECALL=1`，遇缺失或旧版索引立即捕获 `SearchIndexUnavailableError` 短路返回空上下文（严禁回退全量 Markdown 扫描）并异步派生后台预热进程；`mcp_server` 基于 `select` 轮询内置父进程孤儿看门狗与可选空闲超时（`AKB_MCP_WATCHDOG_SECONDS` / `AKB_MCP_IDLE_TIMEOUT_SECONDS`），宿主异常退出后自动回收。
- **结构化提炼容错、`flock` 锁自愈与权限/脱敏加固**：引入结构化 `DistillerError(status_code, stage)` 区分瞬态错误与永久 HTTP 4xx（避免 `401` 等响应体含 `timeout` 字样时误重试），补充多端点故障切换、定向失败维护与 `runtime-status` 近期鉴权失败告警；Worker 与历史批处理锁基于 `fcntl.flock` 实现陈旧死锁互斥自愈回收；可写 `StateStore` 事务与轮转前后日志强制收紧为 `0600` 权限，只读连接保持零 `chmod` 副作用；完善复杂连接串密码脱敏与召回正文不可信数据隔离提示。
- **只读合并审计、检索基准与跨平台分发校验**：`knowledge-audit` / `memory_knowledge_audit` 新增只读 `expired_by_valid_to` 统计样本与 `consolidation_candidates`（`cross_source_groups` Top 25 跨来源同项目/同主题合并候选，不自动改写笔记）；`retrieval_benchmark` 扩展 `candidate_continuation` 与 `expired_valid_to` 用例；CI 新增 `macos-latest` 矩阵，`check_distribution.py` 强制校验 `pyproject.toml`、`__init__.py`、`scripts/akb_schema.py` 三处版本一致并拦截运行态数据库、锁文件、工作树及本机私有配置泄漏。

## 0.8.0 — 2026-11-23

- 检索引擎升级为独立 SQLite FTS5 增量索引（`search-index.sqlite3`）+ 中英混合/标识符分词与跨语概念扩展；修正 `bm25(notes_fts, 0.0, 4.0, 1.0)` 列权重错位并下推 `memory_type`/`session-evidence` SQL 过滤，补充拉丁中缀子串回退；同步阶段合并 `os.scandir` 单遍 stat、以只读校验优先避免空写、按扫描可见范围清理过期索引行并转义目录 `LIKE` 通配符；重构损坏重建与锁竞争分离（`busy`/`locked` 绝不删库）及祖先目录/SQLite 旁车软链校验，并修复早期退出迭代器/测试连接关闭告警。
- `note_neighbors` 缓存路径改用纯内存图解析消除全库反向链接遍历 syscall，`health_report` 与 `memory_health` 新增 `quick` 快速模式；`resolve_note_reference` 支持直接路径 O(1) 短路并对索引读回复验范围边界。
- 强化绝对路径与生命周期去噪：`SessionStart` 取消 `clean_query` 未命中时的 `query=""` 兜底，绝对路径工作区在空查询下仅召回本项目笔记、非空查询仅允许本项目或显式 `scope=user`，拒绝未标作用域的手写笔记噪声。
- Antigravity 接入为一等公民（`memory_sources` / `lifecycle` / `lifecycle_hook` / `memory_sync` / `validate_lifecycle` 六端契约与 `integrations/antigravity-hooks.json`），支持无工作区 Global Chat 召回与 `scope=user` 自动采集；解析阶段跳过 `ERROR`/`CANCELLED` 步骤、使用平衡标签栈剥离嵌套 `<akb-recalled-context>`/`<SYSTEM_MESSAGE>` 后再提取 `<USER_REQUEST>`，并安全关联同目录非软链 `transcript_full.jsonl`（含同步签名追踪与尾部非法 UTF-8 回退保留摘要）。
- `memory_capture` 与 `akb capture` 补全可选 `scope`、`project_path`、`memory_type` 并校验非法参数；`memory_search` 返回附加 `project`/`scope`/`type`/`updated`/`evidence_level`；MCP 帧读取增加 2 MiB `Content-Length`、64 行/16 KiB 头部上限及非 UTF-8 `-32600` 防护。
- 后台提炼固定模型切换至 `gpt-6-luna`（保留历史 `source=gemini-distiller` / `managed_by=akb-distiller` 溯源兼容）；新增 `HTTP 429` 有界退避、`Retry-After` 数字秒数与 HTTP-date 解析、脱敏 HTTP 错误体摘要、写 `distilling` 状态失败防死循环退避、基于线程锁+`fcntl` 侧车锁的日志 5 MiB 轮转与独立 `distiller-worker.log`，以及 `failure-audit` 的 `current_by_error` 聚合维度。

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
