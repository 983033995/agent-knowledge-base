# 验证记录

## 0.9.0 验证记录

日期：2026-11-26（Asia/Shanghai）。基线：`0.9.0`（`main` 合入后）。本记录只陈述实际执行过的验证，严格区分隔离全量测试、合成适配器契约、离线检索基准与真实宿主/生产落地实测。

### 0.9.0 隔离全量与合成适配器契约

| 检查 | 结果 |
|---|---|
| 系统 Python 3.9.6 全量隔离测试（`scripts/run_tests.py`） | `429` 项通过（`skipped=1`） |
| Python 3.15.0 全量隔离测试（`-W error::ResourceWarning`） | `429` 项全通过、零告警 |
| 六端合成适配器契约（`scripts/validate_lifecycle.py`） | `status="passed"`，`cloud_requests=0`，6 端合成适配器契约全通过 |

### 0.9.0 离线检索基准（`scripts/retrieval_benchmark.py`）

| 指标 | 结果 |
|---|---|
| 语料与查询规模 | `query_count=127`，`corpus_note_count=30` |
| 核心检索指标 | `top1_accuracy=0.8505`，`recall_at_3=0.9065`，`mrr_at_3=0.8754` |
| 无答案拒答率 | `no_answer_empty_rate=1.0` |
| 特殊隔离项（`special_cases`） | `scope`、`inactive`、`fixture`、`fixture-opt-in`、`expired_valid_to`、`candidate_continuation` 全为 `1.0` |
| 能力门禁与失败列表 | `capability_gates` 4 项全为 `true`，`failures=[]` |

离线基准基于合成语料评测检索回归与过滤契约，其分数不代表生产召回质量。

### 0.9.0 真实宿主与生产落地实测

1. **真实打包与 `.venv` 安装**：`python -m build --no-isolation` 构建 `agent_knowledge_base_local-0.9.0-py3-none-any.whl`（`154K`）与 `agent_knowledge_base_local-0.9.0.tar.gz`（`239K`），`check_distribution.py` 校验 `2` 份真实产物零违规通过；`.venv` 从 `0.7.0` 升级至 `0.9.0`，并在隔离临时目录实测 `akb status` 退出码 `0`。
2. **真实 Vault 置顶与 `user_version=4` 升级**：为工作区总览概览笔记添加 `context_role: user-overview`；`akb.py search "" --limit 1` 用时 `2.628s` 覆盖 `10,708` 条真实笔记，SQLite 索引升级至 `PRAGMA user_version == 4`。
3. **真实客户端 Hook 启动延迟**（`lifecycle_hook.py <source> start` 实际命令各 10 次）：`codex` 在 `admin-refactor` P50 `257.86ms` / P95 `423.86ms`；`cursor` 在 `bk-group` P50 `284.28ms` / P95 `317.8ms` / Max `345.74ms`；`codex` 在本仓 P50 `359.7ms` / P95 `529.78ms`；`antigravity` 空查询含全局回退 P50 `762.9ms` / P95 `894.56ms`（远低于 `10,000ms` 超时）；空工作区触发 `user-overview` 自动补位（注入的 `<akb-recalled-context>` 完整上下文共 `1,150` 字符，含外层标签、来源与标题元信息；其中概览正文按 `<= 900` 字符截断，与 `scripts/lifecycle.py` 的正文上限口径分别计数）。单项目热命中 P50 均 `< 400ms`，外置卷空查询跨全局/兜底回退约 `760-865ms`。
4. **真实 MCP Server 13 工具与看门狗**：stdio `initialize` 返回 `version="0.9.0"`，`tools/list` 共 `13` 工具（含 `memory_feedback`）；只读 `memory_health` 检查 `10,708` 笔记（`5,019` 长期、`0` 缺失 frontmatter），只读 `memory_knowledge_audit` 用时 `22.71s` 发现 `15` 个跨来源合并候选组（`expired_by_valid_to=0`）；隔离临时库实测 `memory_feedback`（score `16 -> 19 (+3) -> 11 (-5, feedback_warning) -> 16 (clear)`）；`SIGKILL` 父进程看门狗测试 `111.5ms` 自动退出；平稳终止 `7` 个旧 `mcp_server.py` 进程供宿主刷新拉起 `0.9.0`。
5. **单次隔离网关提炼 Canary**（独立临时库 + `max_attempts=1` 单次请求，固定配置型号 `gpt-6-luna`）：`worker_rc=0`、`queue_after=0`、`failed_after=0`、产出 `3` 篇（`knowledge`/`pattern`/`decision`）、零空维护模板、`state.sqlite3` 与 `distiller.log` 权限均为 `0o600`、`worker.lock` 正常释放。
6. **真实 6 源 `akb sync` 只读预演**：耗时 `4.921s`，`applied=false`、`cloud_requests=0`、`read_files=438`、`imported=1219`、`new_notes=1218`、`active_notes=429`、`deduplicated=1`、`conflict_candidates=18`、`errors=[]`。

### 0.9.0 验证边界说明

- 六端合成适配器契约不替代各原生宿主客户端在日常新会话中的长期交互观察。
- 单次隔离网关提炼 Canary 仅验证当前网关连通、结构化输出与权限锁释放，不代表历史失败账本已批量重放或清空；`akb sync` 仅执行只读预演（`applied=false`），未对真实 Vault 批量写入。
- 至少 7 天连续运行稳定观察与至少 20 个真实任务的反馈标注仍作为后续运行期验收项保留。

---

## 0.8.0 验证记录

日期：2026-11-23（Asia/Shanghai）。本记录只陈述实际执行过的验证。已完成 Codex 与 Cursor 跨厂商只读审计、隔离 worktree 并行加固、异构互审放行及主工作区全量复验。

| 检查 | 结果 |
|---|---|
| Python 3.15.0 全量隔离测试（`-W error::ResourceWarning`） | 282 项通过，13.020 秒（0 warning） |
| 系统 Python 3.9.6 全量隔离测试 | 282 项中 281 项通过、1 项跳过（zstd 夹具），11.778 秒 |
| 六来源子进程适配器契约 | 六项均通过（含 `antigravity`）：`SessionStart`（`injectSteps`）、单次采集/排队、两条游标、重复 `stop`/`end` 幂等、工具/`thinking`/元数据/旧注入剥离 |
| Antigravity 全局 Hook 干跑 | `~/.gemini/config/hooks.json` 的 `SessionStart` 与 `Stop` 隔离执行均返回退出码 0、零 stderr、合法 JSON |
| `SessionStart` 绝对路径去噪只读实测 | `lifecycle.recall("<WORKSPACE>/AI/poly-swarm", "")` 与 `"无关测试词XYZ"` 均返回空串（0 字符）；本仓工作区召回正常返回 1,901 字符 |
| wheel 构建与分发检查 | 已重建 `0.8.0` wheel 并通过 `check_distribution.py`（排除私人配置、运行态与 Vault） |
| `gpt-6-luna` 单次隔离 canary | 单次合成请求（0.02 秒）明确捕获脱敏错误：`CLIProxyAPI 返回 HTTP 401：Invalid API key`，未盲目重跑（待用户侧核对 `127.0.0.1:8317` 代理或环境密钥后重试） |

### 0.8.0 离线检索（对比 0.7.0 基线）

| 集划分 | 0.7.0 Top-1 / Recall@3 | 0.8.0 Top-1 / Recall@3 / MRR@3 | 无答案返回空 |
|---|---:|---:|---:|
| 全部 120 条（含 104 可答） | 65.38% / 82.69% | **85.58% / 90.38% / 87.82%** | 100% |
| 留出 35 条（含 24 可答） | 62.50% / 75.00% | **83.33% / 83.33% / 83.33%** | 100% |

所有特殊隔离项（同名项目 `scope`、非活动版本 `inactive`、默认排除 `fixture` 与显式 `fixture-opt-in`）通过率均为 100%。

### 0.8.0 主 Vault（9,884 篇）只读性能实测

| 操作 | 0.8.0 实测前（11-23 剖析） | 初版 FTS5（9,825 篇） | 终版 Codex+Cursor 加固（9,884 篇） |
|---|---:|---:|---:|
| 首次建库 + 搜索 | 4,526.5 ms（旧 JSON） | 17,754.2 ms | 19,671.8 ms（Schema v2 一次性重建） |
| 热缓存 `search_notes`（中位数） | 3,613.5 ms | 447.1 ms | **369.3 ms**（约快 9.8 倍） |
| `iter_notes`（单遍 `scandir`） | 708.9 ms | — | **105.0 ms**（约快 6.8 倍） |
| `build_context`（项目启动召回） | 3,219.8 ms | 238.4 ms | **205.7 ms**（约快 15.7 倍） |
| `read_note_reference`（精确路径） | 3,410.0 ms | 0.59 ms | **0.42 ms**（O(1) 直达） |
| `note_neighbors`（单篇图邻域） | 2,495.8 ms | 2,110.0 ms | **466.9 ms**（纯内存图解析，约快 5.3 倍） |
| `health_report(quick=True)` | — | 335.5 ms | **360.6 ms** |

### 0.8.0 生产只读诊断观察

- `sources` 已发现 `antigravity` 会话 `81` 篇（与原有的 `qoder=3130`、`codex=1230`、`workbuddy=1764`、`deepseek=79`、`cursor=263` 并列）。
- `failure-audit` 汇总：`failed_total=1754`（`current=1171`、`legacy=411`、`already_succeeded=172`），其中 `current_by_error` 为 `HTTP400=747`、`HTTP401=148`、`HTTP429=87`、`HTTP503=97`、`HTTP403=83`、`timeout=5`、`network=3`、`invalid_response=1`。
- 已将膨胀的 94.7 MiB `distiller.log`、残留 `.tmp` 及旧版 64 MiB `search-index.json` 隔离迁移至 `~/.skill-quarantine/2026-11-23/`；新日志已启用 5 MiB 自动轮转，新索引已切换至 `.distiller/search-index.sqlite3`。

---

# 0.7.0 验证记录

日期：2026-10-28（Asia/Shanghai）。本记录只陈述实际执行过的验证。

| 检查 | 结果 |
|---|---|
| Python 3.15.0 全量隔离测试 | 249 项通过，7.955 秒 |
| 系统 Python 3.9.6 全量隔离测试 | 248 项通过、1 项跳过，7.826 秒；跳过 zstd 夹具压缩器 |
| 五来源子进程适配器契约 | 五项均通过：自动返回上下文、单次采集/排队、两条游标、重复 stop/end 幂等、工具/旧注入剥离 |
| 实际固定模型 canary | 一次纯合成请求，8.35 秒；distilled，queue=0，failed=0，生成 3 篇候选知识 |
| 新笔记可信度与来源 | 三篇均含 source_input_hash、evidence_level=model-extracted；未含空维护模板 |
| 默认召回夹具 | 本项目实际 Vault 召回中未出现已知验收夹具文件 |
| 启动召回耗时 | 独立缓存首轮 1,070.19 ms；20 次后续中位数 732.86 ms、最大 791.56 ms |
| wheel | 已构建并检查清单；安装后在独立目录运行 status/help/MCP；首次只读 status 未创建用户数据目录 |
| GitHub CI | Ubuntu Python 3.9/3.14 均通过：[push 运行](https://github.com/983033995/agent-knowledge-base/actions/runs/40646821646) 与 [PR 运行](https://github.com/983033995/agent-knowledge-base/actions/runs/40646873616) |

性能对照为复盘时的同机同项目入口：当时首轮 3,477.56 ms、10 次后续中位数 3,040.10 ms。
两次 Vault 会自然增长，测试不是磁盘冷启动，也不足以证明生产 P95；后续调用中位数约改善 76%。

## 离线检索

120 条合成查询，15 篇笔记；训练 85 条，留出 35 条。每个有答案查询仅标一篇相关笔记。
“lexical-only”对照只关闭本轮中文片段补偿，其他过滤规则一致；不把它说成重装了旧发布版。

| 留出集指标 | 关键词对照 | 加中文片段补偿 |
|---|---:|---:|
| Top-1 | 58.33% | 62.50% |
| Recall@3 | 70.83% | 75.00% |
| 无答案返回空 | 100% | 100% |

全部查询 Recall@3 为 82.69%，同名项目、旧版本、夹具默认排除和显式读取均通过。
相关性仍有明确差距，没有达到规划目标；失败样例继续由 benchmark 输出。
数据只有合成小语料，不能推导真实任务收益，也不能证明跨语言语义检索已经完成。

## 生产只读观察

失败账本 591 条，分类为 current=8、legacy=411、already_succeeded=172，其余分类为 0。
此分类按当前输入状态，旧失败对应的当前版本已成功时优先标记 already_succeeded；不等同于重试 dry-run 的逐记录 stale 判断。
未批量重试、未删除失败记录、未同步原生记忆、未改写旧知识。

知识审计观察到 3,444 篇生成笔记，815 篇满足默认版本/来源筛选，2,629 篇排除；
2,623 篇缺旧版指纹。数量会随正常后台采集继续变化，筛选通过不等于语义正确。
审计覆盖配置搜索范围，标题碰撞可能包含收件箱，因此不与只统计长期目录的旧报告直接比较。

## 尚未完成的验收

- 五端原生客户端当前版本的新会话端到端复验；本轮适配器契约不替代原生证明。
- 至少 7 天持续运行与 20 个真实任务的有用/无关/错误标注。
- 旧来源映射/回填的小批次审阅与执行。
- 当前所有历史 HTTP400/401 的逐请求根因；单次 canary 成功不说明历史记录都已解决。

2026-10-25 的五端原生宿主回执保留在本机，不上传其隔离 Home、凭据、私人会话和插件缓存。

干净 Git archive（不含任何个人配置或运行态）也已执行同一套测试、系统 Python 测试、wheel 构建与清单检查，全部通过。安装后用户配置里的相对 Vault 路径按配置文件目录解析，首次 status 不创建正文或状态目录。
