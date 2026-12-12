# Cline Session Finder (`csf`)

跨平台轻量 CLI 工具（Linux / Windows 通用，零第三方依赖），专门用来替代原生 `cline history`，解决三个日常痛点：

1. **原标题误导**：调用本机 `cline` CLI 自身的 LLM（无头模式）给历史会话生成**真实中文摘要 + 关键词标签**，独立缓存在 `~/.cline-session-finder/summaries.json`（对 `~/.cline` / `~/.cline-sr` 严格只读、零删除保护）。
2. **分不清相似 session**：交互式列表 + 实时预览面板（展示真实摘要、标签、修改过的文件、首尾真实对话与最后回复）。
3. **记不住打开路径**：每条记录明确展示 `cwd`，支持 `csf .`（当前目录）和 `csf dirs`（按目录浏览），选中后**自动 `cd` 到原目录并执行 `cline --id <id>`**。

## 一键安装

### Linux / macOS
```bash
cd cline-session-finder
bash install.sh
```

### Windows (PowerShell)
```powershell
cd cline-session-finder
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

> 可选：安装 `fzf` 后自动启用带实时预览面板的高速检索体验；未安装 `fzf` 时自动降级为内置纯 Python 交互菜单（支持序号选择、`p<序号>` 预览、`/关键词` 过滤）。

## 常用命令

```bash
# 1. 调用本机 cline CLI 自动为最近 15 条未总结会话生成真实摘要与标签（增量缓存，不重复跑）
csf summarize
csf summarize -n 30              # 最多总结 30 条（-n 0 表示全部）
csf summarize --heuristic-only   # 不调用 LLM，零耗时用本地对话首尾+涉及文件生成预览缓存

# 2. 交互式搜索并自动 cd + cline --id 恢复（替代 cline history）
csf                              # 浏览全部真实会话（默认过滤 /tmp 测试与非交互会话）
csf proxy                        # 按摘要 / 标签 / 目录 / 涉及文件 / ID 检索
csf proxy --deep                 # 同时全文搜索对话正文
csf .                            # 仅看当前目录（及子目录）下的会话
csf dirs                         # 按工作目录分组浏览，先选目录再选会话

# 3. 辅助命令
csf find --list                  # 纯文本列出，不进入交互
csf find --print-cmd             # 选中后仅打印 `cd ... && cline --id ...` 命令
csf preview <session_id>         # 查看单条会话的完整精华预览
csf rename <session_id> "修复代理超时" --tags proxy,timeout
```
