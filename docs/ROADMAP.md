# 发展路线与验收

更新：2026-11-26（对应 0.9.0）。目标是个人多客户端的可靠知识中枢，保留 Markdown 单一事实源。
本计划区分可在一次实现中验证的功能，与必须经过真实使用才能获得的证据。

| 工作项 | 当前已落地能力 | 验收方式 |
|---|---|---|
| GitHub 代码基线 | 私有仓库、逻辑分组可恢复提交与三处版本真源对齐 | 远端分支 SHA 比对与 `check_distribution.py` |
| Schema 与解析契约 | `akb_schema.py` 单源常量/类型血统、多行 YAML（列表/注释/`|`/`>`）与严格只读 `health` | 跨模块一致性与零文件系统副作用单测 |
| 检索引擎与防阻塞召回 | SQLite FTS5 增量索引、有界候选续扫、Hook 1 MiB 保护与 `AKB_HOOK_FAST_RECALL` 冷索引短路预热 | 冷索引不回退全库扫描单测与相同语料耗时 |
| 上下文防垄断与补位 | `source_session` 同源去重、空查询 `context_role: user-overview` / `pinned: true` 限量 1 条补位 | 多篇同会话去重与空查询作用域隔离单测 |
| 时效与持久反馈闭环 | frontmatter `valid_to` 到期默认隐藏、`akb feedback` / `memory_feedback` 权重联动与告警 | 隔离状态库持久化与模型/手工笔记差异化升降权测试 |
| 失败账本与只读知识审计 | 结构化 `DistillerError` 状态分层、`expired_by_valid_to` 与 `consolidation_candidates` 合并候选 | HTTP 4xx 防误重试、零写入与跨来源分组确定性测试 |
| 运行态锁与 MCP 守护 | `flock` 陈旧死锁互斥自愈、可写状态/日志 `0600` 权限、MCP `select` 父进程孤儿看门狗 | 多进程抢锁、管道孤儿退出与权限保持测试 |
| 召回评测与跨平台交付 | 含续扫与 `valid_to` 过期隔离的离线基准、Ubuntu + macOS CI 矩阵、wheel 违禁文件拦截 | `retrieval_benchmark.py`、双平台 CI 与打包契约测试 |
| 六端原生升级验收 | 保留历史回执，具备六来源统一子进程适配器契约 | 仍需各宿主客户端逐端新会话真实回执 |
| 真实任务收益 | 通过 `akb feedback` / `memory_feedback` 记录 `helpful`/`outdated`/`irrelevant` 及原因 | 至少 20 个真实日常任务，不能用合成基准题代替 |
| 连续稳定观察 | 周期性有界只读检查（冷启动耗时、孤儿进程、失败账本与合并候选） | 至少 7 天，不把代码合入当天称为完成观察 |

下一步按证据推进：
1. 基于 `failure-audit` 与结构化 HTTP 错误分类，仅在确认端点鉴权/配额恢复后对当前有效输入做小批量 `--dry-run` 核验与定向重放，不全量盲目重试。
2. 结合 `knowledge-audit` 的 `expired_by_valid_to` 与 `consolidation_candidates`，分批由人工审阅跨来源同主题笔记、补齐阶段性结论的 `valid_to` 或标记 `superseded`，不执行自动覆写合并。
3. 在日常编码与排障任务中持续通过 `memory_feedback` / `akb feedback` 积累真实正负向反馈，核验模型提炼过期隐藏与手工笔记降权告警对启动召回信噪比的实际改善。
4. 在六端原生客户端新会话中补充 0.9.0 真实回执（记录来源、代码版本、冷热启动表现、反馈闭环与进程退出状态），不以子进程契约测试冒充宿主验收。
5. 只有在现有 SQLite FTS5、同源去重与反馈调权在真实多语种/跨仓任务中仍暴露可复现盲区时，才评估额外重排组件。

当前不扩展独立 Web 控制台、公开远程服务、多租户或图数据库。知识数量增加不是验收条件。
