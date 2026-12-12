# Cline Session Finder (`csf`) — k9s 风格终端 UI

零第三方依赖的跨平台（Linux / macOS / Windows 10+ 原生终端）**k9s 风格 TUI**，专门替代原生 `cline history`，解决三个日常痛点：

1. **原标题误导**：按 `s` 或运行 `csf summarize`，调用本机 `cline` CLI 自身的 LLM（隔离临时目录无头模式）生成**真实中文摘要 + 关键词标签**，独立缓存在 `~/.cline-session-finder/summaries.json`（对 `~/.cline` / `~/.cline-sr` 严格只读、零删除保护）。
2. **分不清相似 session**：k9s 经典三栏顶部状态头 + 精准中文对齐表格 + 底部实时预览抽屉（展示工作目录、真实摘要、涉及文件、首尾关键对话），按 `d` 可进入全屏可滚动对话详情。
3. **记不住打开路径**：显著展示 `cwd`，按 `p` 或输入 `:dirs` 按目录分组钻取，按 `w` 或 `csf .` 仅看当前目录；选中后按 `Enter` **自动 `cd` 到原目录并执行 `cline --id <id>`**。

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

## 界面快捷键（k9s 风格）

| 快捷键 | 功能 |
| :--- | :--- |
| `j` / `k` / `↑` / `↓` / `g` / `G` | 上下移动、跳到首尾（`Ctrl-d` / `Ctrl-u` 半页翻页） |
| `Enter` | 退出 TUI，**自动 `cd` 到原工作目录并执行 `cline --id <id>`** |
| `/` | 打开 k9s 实时过滤栏（支持中英文，匹配摘要/标签/目录/涉及文件/ID） |
| `:` | 打开 k9s 命令栏（见下表） |
| `d` | 全屏详情/对话视图（Describe），支持 `j/k/PgDn` 滚动，`Esc` 返回 |
| `s` | 就地调用本机 `cline` CLI 为当前选中会话生成真实 LLM 摘要与标签 |
| `r` | 手动编辑当前会话的摘要与标签 |
| `f` | 收藏 / 取消收藏（收藏会话自动置顶） |
| `c` | 复制 `cd <cwd> && cline --id <id>` 恢复命令（支持 OSC-52 跨 SSH 剪贴板） |
| `p` | 切换「按目录分组 (`Directories`)」视图，回车钻取该目录会话 |
| `w` | 切换「仅看当前目录 (`.`)」 |
| `v` | 展开 / 收起底部实时预览抽屉 |
| `a` | 显示 / 隐藏 `/tmp` 非交互测试会话与 Subagent |
| `R` | 重新扫描磁盘与 `cline history --json` 刷新 |
| `?` / `q` | 帮助速查 / 退出 |

## k9s 命令模式（按 `:` 输入）

- `:dirs` — 切换到按目录分组视图
- `:sessions` / `:all` — 重置过滤并回到全部会话
- `:here` — 仅看当前目录会话
- `:idle` — 仅看活跃中 (`idle`) 会话
- `:fav` — 仅看收藏会话
- `:deep <关键词>` — 全文搜索对话正文
- `:summarize` / `:summarize 5` — 总结当前会话 / 批量总结前 5 条未总结会话
- `:q` / `:quit` — 退出

## 常用命令行入口

```bash
csf                        # 启动 k9s 风格 TUI
csf proxy                  # 带初始过滤词启动 TUI
csf .                      # 仅看当前目录会话
csf dirs                   # 直接进入按目录分组视图
csf summarize -n 20        # 批量调用 cline CLI 生成真实摘要缓存
csf find --list            # 纯文本列表输出（供管道/脚本使用）
```

## TaskComplete Hook（任务结束自动异步写入摘要）

```bash
# 全局安装（Linux/macOS -> ~/Documents/Cline/Hooks/TaskComplete；Windows -> TaskComplete.ps1）
csf hook install

# 或仅安装到当前工作区 (.clinerules/hooks/)
csf hook install --workspace

# 查看 Hook 安装状态与最近后台摘要日志
csf hook status

# 安全卸载（仅卸载由 csf 管理的 Hook，不会误删自定义 Hook）
csf hook uninstall
```

特性说明：
- **零阻塞**：Hook 在 30ms 内返回 `{"cancel": false}`，并在独立后台进程完成总结与写入；
- **三重防递归**：环境变量 `CSF_IN_HOOK_SUMMARIZE=1` + 临时目录守卫 + 会话文件锁，绝不会死循环触发；
- **尊重手动标题**：通过 `r` / `csf rename` 手动标注的摘要（`source: manual`）不会被自动 Hook 覆盖。
