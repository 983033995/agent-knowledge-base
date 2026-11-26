# 运维与恢复

## 只读诊断

```sh
akb status
akb health
akb runtime-status
akb failure-audit
akb knowledge-audit
akb distill-retry --dry-run --error-contains "HTTP 400" --limit 3
```

failure-audit 返回聚合分类与 `current_by_error`（按当前输入的错因聚合），不输出会话正文、原始错误或私人路径；分类优先级包括越界、缺失、不可读、审计中变化、已成功、过期、旧格式、当前。它不证明上游已经恢复。`health`（含 `--quick` 基于索引体检）全程严格只读，不创建缺失目录，也不触发旧版索引迁移。knowledge-audit 汇总配置搜索范围，包含长期笔记之外的收件箱与其他可搜索目录；generated 字段才是生成笔记的专项计数，同时只读输出 `expired_by_valid_to`（已严格超过 `valid_to` 有效期的非停用笔记统计与样本）以及 `consolidation_candidates`（`cross_source_groups` 跨来源同项目/同规范主题合并候选分组，最多前 25 组，绝不自动合并或改写文件）。

队列为零时 worker 不运行正常。发现本地来源不等于客户端连接；never_synced 不等于生命周期没有采集。两条链路应分别检查。

`runtime-status` 的 `distillation_auth_failing` 表示失败账本中有近期的 HTTP 401/403，整体状态为 `error`。`recent_auth_failures` 是窗口内的失败条数，`auth_alert_window_hours` 是实际使用的小时数。环境变量 `AKB_AUTH_ALERT_WINDOW_HOURS` 默认 24，必须是大于零的有限数字，非法值回退到 24。该检查只读取本地账本，不请求端点或启动 worker。

看到告警时，先核对提炼端点是否正确、密钥是否有效且有访问该端点的权限。如果使用 `auth_command`，检查脚本是否能成功返回有效凭据。修复后，用 `akb distill-retry --dry-run --note "笔记名" --limit 1` 或 `akb distill-retry --dry-run --error-contains "HTTP 401" --limit 1` 确认范围，再去掉 `--dry-run` 定向重放。重放入队后还需确认该笔记的提炼结果。

## 时效治理与质量反馈闭环

阶段性结论、临时排障绕行方案或版本过渡决策可在 frontmatter 设置 `valid_to`（`YYYY-MM-DD` 按当日结束前有效、严格晚于该日过期，或完整 ISO-8601 时间戳）。到期笔记在常规检索与启动召回中默认隐藏，显式传入 `--include-inactive` / `include_inactive=true` 仍可回溯查阅；`knowledge-audit` 的 `expired_by_valid_to` 会列出仍处于非停用状态但已超期的笔记供人工归档。全局笔记（`scope: user`）在空查询启动下默认排除，仅显式标记 `context_role: user-overview` 或 `pinned: true` 的活跃未过期概览可在项目命中不足上限时最多补位 1 条（摘要不超过 900 字符，不挤占已有项目命中）。

使用 `akb feedback <note_ref> --vote helpful|outdated|irrelevant|clear [--reason ...] [--source ...] [--json]` 或 MCP 工具 `memory_feedback`，可在不改写 Markdown 正文的前提下，按解析后 Vault 路径命名空间（`feedback:<resolved_vault>`）在 `state.sqlite3` 中原子记录质量反馈：`helpful` 在检索排序中加权 `+3`；模型提炼笔记被标为 `outdated` 或 `irrelevant` 时默认检索隐藏；手工笔记收到负向反馈则降权 `-5` 并附告警标识，待人工确认后再修订正文、补充 `valid_to` 或更新 `status`。`--vote clear` 可清除已有反馈。

## 提炼与恢复边界

新笔记的 evidence_level=model-extracted 表示模型整理，必须对照来源和实际结果复核。不要把助手声称执行、计划或模型自评当成验证凭证。

提炼请求通过结构化 `DistillerError(status_code, stage)` 区分瞬态故障（如网络中断、`408/429/5xx`）与永久 HTTP 4xx（如 `400/401/403/404/422`，即使响应文本含 `timeout` 字样也不误判重试）。格式不合格响应进入失败账本。发布恢复使用独立计数与退避，耗尽后隔离。保留的 publication 指针和人工修改供修复后恢复；不要删掉或改写人工内容来过检查。普通重复 enqueue 不应自动重新开启隔离的恢复窗口，使用显式 retry。Worker 与历史批处理锁通过 `fcntl.flock` 互斥回收已退出的死进程锁或超时空锁，不会误抢活跃进程持有的锁。

```sh
AKB_DISTILLER_AUTOSTART=0 akb distill-retry --error-contains "发布恢复失败" --limit 1
```

这条命令会改变运行队列，执行前必须先检查 dry-run 和输入范围。关闭 autostart 后仅排队；不把“入队成功”称为模型成功。历史回填使用独立命名空间，旧批次 scope 未验证时不能恢复。

## 配置与安装恢复

源码检出继续使用本机 config.json/distiller.json，既有用户 Hook 的脚本路径可保留。安装版默认状态在 ~/.local/share/agent-knowledge-base，AKB_HOME 可覆盖。AKB_CONFIG 与 AKB_DISTILLER_CONFIG 指向具体文件，AKB_VAULT 对正文位置拥有最高优先级。显式用户配置拥有其 Vault，安装启动器不会再强行覆盖。

生命周期 Hook 标准输入上限为 1,048,576 字符（超限安全降级且不回显载荷）；`SessionStart` 自动注入局部 `AKB_HOOK_FAST_RECALL=1`，若 `search-index.sqlite3` 缺失或版本待升级则立即跳过全量扫描返回空上下文，并在允许自启动时派生脱离会话的后台进程预热索引。MCP stdio 服务内置基于 `select` 的父进程孤儿看门狗（可通过 `AKB_MCP_WATCHDOG_SECONDS` 与 `AKB_MCP_IDLE_TIMEOUT_SECONDS` 调整轮询周期与空闲退出阈值），避免宿主异常终止后残留孤儿进程。可写 `StateStore` 事务以及 `distiller.log` / `distiller-worker.log`（含轮转分片）自动收紧文件权限为 `0600`；只读访问不创建数据库且不修改既有文件权限。

提炼鉴权优先使用环境变量中的密钥。未提供环境变量密钥而配置了非空 `auth_command` 时，脚本出错或未返回有效凭据会让本次提炼请求失败，不再回退到 CLIProxyAPI 配置。未配置 `auth_command` 时，仍可从 `~/.cli-proxy-api/config.yaml`（或 `CLIPROXY_CONFIG` 指定的文件）读取密钥。

构建 wheel 只包含源码和配置示例，默认关闭提炼、不自动跟随 Obsidian，`check_distribution.py` 强制核验三处版本号一致并阻断运行态 `.sqlite3`/`.lock` 与本机私有配置入包。要连接现有 Vault 和模型，应明确配置绝对路径及外发范围，再启用；不把默认安装指向个人主库。

更新前保存当前 commit 和配置原字节。代码回滚用新分支或恢复明确文件，不 reset/force-push，不回滚或删除运行数据。`state.sqlite3` 表结构保持兼容（持久反馈使用独立命名空间文档存储）；`search-index.sqlite3` 随 `valid_to` 等字段升级 `INDEX_SCHEMA_VERSION`，常规检索会自动增量重建，启动 Hook 下则延后至后台预热。

卸载安装包可用 `python -m pip uninstall agent-knowledge-base-local`；数据和本机配置保留。Hook/MCP snippets 只是模板，合并时保留已有条目；卸载时仅移除 AKB 对应条目，不覆盖整个客户端文件。客户端信任和加载状态按各端正常流程验证，不自动放宽权限。
