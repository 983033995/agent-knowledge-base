# 参与贡献

欢迎通过 GitHub Issues 提交可复现的反馈。公开可见不等于开源授权，使用和再分发以 [LICENSE](LICENSE) 为准。

## 分支与合并

- `main` 是默认分支，保持可安装、可验证。日常变更通过 PR 合并，不在主分支直接提交。
- 从最新 `main` 创建短期分支，如 `feat/retrieval-scope`、`fix/hook-timeout`、`docs/setup`。分支只处理一件事，不长期保留个人分支。合并后删除来源分支，外部贡献者在自己的 fork 上作业。
- PR 按[模板](.github/pull_request_template.md)说明修改动机、影响范围、验证与回退。用草稿 PR 标明尚未准备好评审的修改。
- 合并前检查相关 CI 和反馈。通常用 squash merge 保持主线可读；不要对共享分支强推。只有经过维护者确认的历史清理等维护操作例外。
- 版本使用 `vMAJOR.MINOR.PATCH` 标签。打标签前更新 [CHANGELOG](CHANGELOG.md)，在干净环境验证安装；发布后不要移动标签，修复用新版本。

## 本地验证

需要 Python 3.9+；涉及 DeepSeek 适配器契约还需要 Node.js。先运行：

```sh
python3 scripts/run_tests.py
```

涉及抓取、检索、适配器、安装或发行包的改动，再按 [CI 配置](.github/workflows/ci.yml)运行对应检查。AutoDev MVP 有[独立检查](.github/workflows/autodev-mvp.yml)。如果跳过了检查，请说明原因。

## 公开内容的边界

用合成数据和相对路径复现问题。不要提交 Token、真实账户名或盘符、私人 Vault、完整会话或运行时配置，也不要把它们粘贴到 Issue、PR、截图和日志。提交前检查暂存 diff；如需报告安全问题，使用仓库的私下通报渠道（如果可用），不要公开贴出细节。
