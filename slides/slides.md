---
theme: default
title: Cline Session Finder (csf)
info: |
  k9s 风格的跨平台 Cline CLI 会话管理终端工具
colorSchema: dark
transition: slide-left
mdc: true
---

<div class="h-full flex flex-col justify-center">
  <div class="mb-4 flex gap-2">
    <span class="k9s-badge">Zero Dependency</span>
    <span class="k9s-badge">Linux · macOS · Windows</span>
    <span class="k9s-badge">k9s-style TUI</span>
  </div>

  <h1 class="!text-5xl font-bold tracking-tight bg-gradient-to-r from-cyan-300 via-sky-300 to-emerald-300 bg-clip-text text-transparent">
    Cline Session Finder (csf)
  </h1>

  <p class="text-xl text-slate-300 mt-4 max-w-2xl leading-relaxed">
    替代原生 <code class="text-cyan-300">cline history</code> 的 k9s 风格终端工具：<br/>
    用 Cline 自身 LLM 消灭误导性标题 · 按目录快速钻取 · 回车自动 <code class="text-emerald-300">cd + 恢复</code>
  </p>

  <div class="mt-10 grid grid-cols-3 gap-4 max-w-2xl text-sm">
    <div class="k9s-card k9s-card-cyan">
      <div class="text-cyan-300 font-bold mb-1">1 秒定位会话</div>
      <div class="text-slate-400">真实中文摘要 + 标签 + 实时预览</div>
    </div>
    <div class="k9s-card k9s-card-green">
      <div class="text-emerald-300 font-bold mb-1">告别记忆路径</div>
      <div class="text-slate-400">目录钻取 + 回车自动 cd 恢复</div>
    </div>
    <div class="k9s-card k9s-card-amber">
      <div class="text-amber-300 font-bold mb-1">严格只读保护</div>
      <div class="text-slate-400">零删除、零侵入原始 .cline* 数据</div>
    </div>
  </div>
</div>

---

# 为什么原生 `cline history` 日常不够用？

高频使用 Cline CLI（Linux / Windows）后，历史记录会迅速退化为「信息黑盒」：

<div class="grid grid-cols-3 gap-5 mt-8">
  <div v-click class="k9s-card border-rose-500/40">
    <div class="text-rose-400 font-bold text-lg mb-2">01 · 标题严重误导</div>
    <p class="text-sm text-slate-300 leading-relaxed">
      原生标题通常只截取第一句输入，例如：
    </p>
    <div class="mt-3 p-2 rounded bg-slate-900 font-mono text-xs text-rose-300">
      "hi"<br/>
      "帮我看下这个报错"<br/>
      "&lt;user_input mode='act'&gt;继续&lt;/user_input&gt;"
    </div>
    <p class="text-xs text-slate-400 mt-3">两天后根本不知道每条会话真正做了什么。</p>
  </div>

  <div v-click class="k9s-card border-amber-500/40">
    <div class="text-amber-400 font-bold text-lg mb-2">02 · 相似会话难区分</div>
    <p class="text-sm text-slate-300 leading-relaxed">
      几十条历史记录线性堆叠，还夹杂大量噪音：
    </p>
    <ul class="text-xs text-slate-400 mt-3 space-y-1.5 list-disc pl-4">
      <li><code class="text-slate-300">/tmp/cline-autonomy-*</code> 自动测试会话</li>
      <li><code class="text-slate-300">isSubagent</code> 子任务碎片</li>
      <li>无法直接看到修改了哪些文件、最后结论是什么</li>
    </ul>
  </div>

  <div v-click class="k9s-card border-cyan-500/40">
    <div class="text-cyan-400 font-bold text-lg mb-2">03 · 记不住打开路径</div>
    <p class="text-sm text-slate-300 leading-relaxed">
      每次恢复旧会话都要重复「考古三连」：
    </p>
    <ol class="text-xs text-slate-400 mt-3 space-y-1.5 list-decimal pl-4">
      <li>回忆这个任务当初在哪个目录开的</li>
      <li>手动 <code class="text-slate-300">cd /path/to/project</code></li>
      <li>复制一长串 <code class="text-slate-300">sessionId</code> 再执行恢复</li>
    </ol>
  </div>
</div>

---

# 核心应用场景（Use Cases）

<div class="grid grid-cols-2 gap-5 mt-6">
  <div v-click class="k9s-card k9s-card-cyan">
    <div class="flex items-center justify-between mb-2">
      <span class="text-cyan-300 font-bold text-base">场景 1 · 多项目并行开发</span>
      <code class="text-xs text-cyan-200 bg-cyan-950 px-2 py-0.5 rounded">csf . / csf dirs</code>
    </div>
    <p class="text-sm text-slate-300 leading-relaxed">
      在某个仓库里直接敲 <code class="text-cyan-300">csf .</code>，只看当前目录及子目录的会话；或按 <code class="text-cyan-300">p</code> / <code class="text-cyan-300">:dirs</code> 按项目目录聚合钻取，彻底告别目录混乱。
    </p>
  </div>

  <div v-click class="k9s-card k9s-card-green">
    <div class="flex items-center justify-between mb-2">
      <span class="text-emerald-300 font-bold text-base">场景 2 · 跨周回溯排障</span>
      <code class="text-xs text-emerald-200 bg-emerald-950 px-2 py-0.5 rounded">/ 过滤 · :deep</code>
    </div>
    <p class="text-sm text-slate-300 leading-relaxed">
      只记得「上周修过一个代理超时」，直接按 <code class="text-emerald-300">/</code> 搜摘要、标签与修改过的文件名；记不清关键词还能用 <code class="text-emerald-300">:deep 报错码</code> 全文检索对话正文。
    </p>
  </div>

  <div v-click class="k9s-card k9s-card-amber">
    <div class="flex items-center justify-between mb-2">
      <span class="text-amber-300 font-bold text-base">场景 3 · 远程 Linux 无桌面开发</span>
      <code class="text-xs text-amber-200 bg-amber-950 px-2 py-0.5 rounded">SSH + OSC-52</code>
    </div>
    <p class="text-sm text-slate-300 leading-relaxed">
      纯终端全键盘操作（Vim 风格 <code class="text-amber-300">j/k/g/G</code>），不依赖浏览器与端口转发；按 <code class="text-amber-300">c</code> 通过 OSC-52 跨 SSH 直接复制恢复命令到本机剪贴板。
    </p>
  </div>

  <div v-click class="k9s-card border-purple-500/40">
    <div class="flex items-center justify-between mb-2">
      <span class="text-purple-300 font-bold text-base">场景 4 · Linux & Windows 双端无缝切换</span>
      <code class="text-xs text-purple-200 bg-purple-950 px-2 py-0.5 rounded">零 pip 依赖</code>
    </div>
    <p class="text-sm text-slate-300 leading-relaxed">
      单文件 Python 3 标准库实现，自带 <code class="text-purple-300">install.sh</code> 与 <code class="text-purple-300">install.ps1</code>。无需装 <code class="text-purple-300">fzf</code> 或第三方包，Windows Terminal / PowerShell / Linux SSH 体验完全一致。
    </p>
  </div>
</div>

---

# 日常便利性：Before vs After 对比

<div class="mt-6">

| 高频操作 | 原生 `cline history` | 使用 `csf`（k9s 风格 TUI） |
| :--- | :--- | :--- |
| **辨别会话内容** | 靠首句截断标题盲猜，极易误判 | **LLM 真实中文摘要 + 标签 + 底部实时预览抽屉** |
| **过滤测试噪音** | `/tmp/` 自动化测试与真实会话混杂 | **默认自动隐藏**噪音与 Subagent，按 `a` 一键切换 |
| **按目录找会话** | 需要肉眼扫路径或手动 `grep` | **`csf .` 看当前目录，`p` / `:dirs` 目录钻取** |
| **恢复目标会话** | 记目录 → 手动 `cd` → 粘 ID → `cline --id` | **选中按 `Enter`，自动 `cd` 到原目录并启动恢复** |
| **查看历史上下文** | 必须先恢复进会话才能看 | **按 `d` 全屏 Describe 滚动浏览，满意再回车恢复** |
| **安装与启动成本** | — | **零第三方依赖，启动 < 30ms，原数据严格只读** |

</div>

<div class="mt-6 k9s-card k9s-card-green text-sm text-slate-200">
  💡 <strong>核心体验跃迁：</strong>从「翻日志 + 记路径 + 敲命令」变成「像用 <code>k9s</code> 管理 Pod 一样，3 秒定位并直达任意历史会话」。
</div>

---

# k9s 风格终端界面与交互一览

<div class="term-box mt-2">Context:  Cline CLI (single-cline)  &lt;enter&gt; Resume (cd+cline)   &lt;s&gt; LLM Summarize   &lt;/&gt; Filter      ▄▀▀ ▄▀▀ █▀
Scope:    all                       &lt;d&gt;     Describe / Chat     &lt;r&gt; Rename / Tag    &lt;:&gt; Command     █   ▀▄  █▀
Sessions: 22 total · 1 idle · 18 sum&lt;c&gt;     Copy Resume Cmd     &lt;p&gt; Dirs View       &lt;f&gt; Favorite     ▀▀ ▀▀  ▀
Filter:   none | Noise: hidden      &lt;v&gt;     Toggle Preview      &lt;w&gt; This Dir (.)    &lt;?&gt; Help &lt;q&gt;Quit  k9s-style
┌───────────────────────────────────────── Sessions(all)[5] ──────────────────────────────────────────┐
│ ★ STATUS  UPDATED      DIRECTORY (CWD)       MODEL       SUMMARY / TAGS                             │
│ ★ ● idle  12-03 09:05  ~/ac/hardness         GaussO6.1   排查压力测试内存泄漏并优化连接池 #perf   │
│   done    12-04 08:28  ~/ac/tmp              GaussO6.1   修复 sr-proxy 鉴权超时重试 Bug #proxy      │
│   done    12-02 16:36  ~/ac/cc               GaussO3.7   重构构建脚本并补齐单测覆盖率 #ci           │
└─────────────────────────────────────────────────────────────────────────────────────────────────────┘
┌───────────────────────────────────── Preview [1796286084013_n9x8k] ─────────────────────────────────┐
│ CWD:  /home/qaz/ac/hardness                                                                         │
│ 摘要: 排查压力测试内存泄漏并优化连接池 [cline-llm]                                                  │
│ 文件: pool.go, worker_test.go, metrics.go                                                           │
│ 命令: cd /home/qaz/ac/hardness &amp;&amp; cline --id 1796286084013_n9x8k                                    │
│ 用户: 帮我定位压测 30 分钟后 RSS 持续上涨的原因并修复                                               │
└─────────────────────────────────────────────────────────────────────────────────────────────────────┘
[ sessions ]  就绪 | 按 / 过滤 · : 命令 · s 生成真实摘要 · Enter 自动 cd 恢复               csf · 只读保护</div>

<div class="grid grid-cols-4 gap-3 mt-3 text-xs">
  <div class="k9s-card"><code class="text-cyan-300">/</code> 实时过滤 · <code class="text-amber-300">:</code> 命令栏</div>
  <div class="k9s-card"><code class="text-cyan-300">s</code> LLM 总结 · <code class="text-cyan-300">r</code> 手动改名</div>
  <div class="k9s-card"><code class="text-cyan-300">d</code> 全屏详情 · <code class="text-cyan-300">p</code> 目录视图</div>
  <div class="k9s-card"><code class="text-emerald-300">Enter</code> 自动 <code class="text-emerald-300">cd + cline</code></div>
</div>

---

# 整体架构图（System Architecture）

```mermaid {scale: 0.82}
flowchart LR
    subgraph Sources["数据源层 (严格只读 · 零删除保护)"]
        D1["~/.cline & ~/.cline-sr<br/>sessions/*.messages.json"]
        D2["sessions.db<br/>SQLite (mode=ro)"]
        D3["cline history --json<br/>运行时元数据"]
    end

    subgraph Engine["csf.py 核心引擎 (Python Stdlib 零依赖)"]
        A1["单 cline 聚合去重<br/>按 sessionId 合并"]
        A2["噪音过滤<br/>/tmp · non-interactive · subagent"]
        A3["对话精华提取<br/>首尾指令 + 涉及文件"]
        A4["LLM 摘要器<br/>隔离目录无头调用 cline"]
        A5[("独立缓存<br/>~/.cline-session-finder/<br/>summaries.json")]
    end

    subgraph UI["交互与执行层 (跨平台原生终端)"]
        U1["k9s TUI 渲染引擎<br/>CJK 宽度对齐 · 备用屏幕"]
        U2["操作执行<br/>os.chdir(cwd) + cline --id<br/>OSC-52 剪贴板"]
    end

    D1 --> A1
    D2 --> A1
    D3 --> A1
    A1 --> A2 --> A3
    A3 --> A4 --> A5
    A5 --> U1
    A2 --> U1
    U1 --> U2
```

---

# 工作原理（一）：如何用 `cline` 自身消灭误导性标题？

<div class="grid grid-cols-12 gap-5 mt-3 items-center">
  <div class="col-span-7">

```mermaid {scale: 0.72}
sequenceDiagram
    autonumber
    participant User as 用户 (按 s / csf summarize)
    participant CSF as csf.py 摘要引擎
    participant Tmp as /tmp/csf-summarize-tmp
    participant Cline as 本机 cline CLI (LLM)
    participant Cache as summaries.json

    User->>CSF: 触发总结
    CSF->>CSF: 读取 .messages.json，提取精华<br/>(首尾用户消息 + 最后回复 + 涉及文件)
    CSF->>Tmp: 切换至隔离临时目录
    CSF->>Cline: cline --json "<禁止调工具，仅输出 JSON 摘要>"
    Cline-->>CSF: {"summary": "...", "tags": [...]}
    CSF->>Cache: 按 mtime 原子写入摘要与标签
    CSF-->>User: 列表与预览实时更新
```

  </div>

  <div class="col-span-5 space-y-3 text-sm">
    <div class="k9s-card k9s-card-cyan">
      <div class="text-cyan-300 font-bold mb-1">1. 高信噪比精华压缩</div>
      <div class="text-xs text-slate-300">只抽取首尾 4 轮用户诉求、助手最终结论与工具触及的文件列表（&lt;2400 字），速度快且省 Token。</div>
    </div>
    <div class="k9s-card k9s-card-green">
      <div class="text-emerald-300 font-bold mb-1">2. 临时目录隔离 + 自动过滤</div>
      <div class="text-xs text-slate-300">在临时目录无头运行且禁止调用工具，绝不污染真实项目；生成的总结记录也会被噪音规则自动隐藏。</div>
    </div>
    <div class="k9s-card k9s-card-amber">
      <div class="text-amber-300 font-bold mb-1">3. 增量缓存 + 启发式兜底</div>
      <div class="text-xs text-slate-300">对比文件 <code>mtime</code>，已总结会话不重复调用；离线或 LLM 异常时自动降级为本地启发式摘要。</div>
    </div>
  </div>
</div>

---

# 工作原理（二）：零依赖跨平台 k9s TUI 引擎

为什么能做到 **无需 `pip install`**、**Linux & Windows 一致体验**、**启动 < 30ms**？

<div class="grid grid-cols-3 gap-5 mt-6">
  <div v-click class="k9s-card k9s-card-cyan">
    <div class="text-cyan-300 font-bold text-base mb-2">1. 双平台原生终端驱动</div>
    <ul class="text-xs text-slate-300 space-y-2 list-disc pl-4 leading-relaxed">
      <li><strong>Linux / macOS：</strong><code>termios</code> + <code>tty.setraw</code> + <code>select</code> 读取完整 UTF-8 中文输入，监听 <code>SIGWINCH</code> 自适应缩放</li>
      <li><strong>Windows 10/11：</strong><code>msvcrt.getwch</code> + <code>ctypes</code> 开启 <code>ENABLE_VIRTUAL_TERMINAL_PROCESSING</code></li>
      <li>统一使用备用屏幕 <code>\x1b[?1049h/l</code>，退出后原终端干净如初</li>
    </ul>
  </div>

  <div v-click class="k9s-card k9s-card-green">
    <div class="text-emerald-300 font-bold text-base mb-2">2. 精准 CJK 排版与防破框</div>
    <ul class="text-xs text-slate-300 space-y-2 list-disc pl-4 leading-relaxed">
      <li>基于标准库 <code>unicodedata.east_asian_width</code> 精确区分中文（2 列）与英文（1 列）</li>
      <li>实现 ANSI 感知的 <code>clip_ansi</code> / <code>fit_ansi</code>，在 <code>60x18</code> 极窄终端下也不会溢出边框</li>
      <li>整帧拼接单次写入，翻页与实时过滤零闪烁</li>
    </ul>
  </div>

  <div v-click class="k9s-card k9s-card-amber">
    <div class="text-amber-300 font-bold text-base mb-2">3. 无缝移交与跨 SSH 剪贴板</div>
    <ul class="text-xs text-slate-300 space-y-2 list-disc pl-4 leading-relaxed">
      <li>按 <code>Enter</code> 先恢复终端状态，再 <code>os.chdir(cwd)</code> 并直接执行 <code>cline --id &lt;id&gt;</code></li>
      <li>按 <code>c</code> 优先调用系统剪贴板（<code>clip</code> / <code>pbcopy</code> / <code>xclip</code>），无桌面 SSH 自动降级为 <strong>OSC-52</strong> 转义序列</li>
    </ul>
  </div>
</div>

---

# 一分钟上手与常用命令速查

<div class="grid grid-cols-2 gap-6 mt-5">
  <div>
    <h3 class="text-cyan-300 font-bold mb-2">一键安装（Linux / Windows）</h3>

```bash
# Linux / macOS -> 安装至 ~/.local/bin/csf
cd cline-session-finder
bash install.sh
```

```powershell
# Windows (PowerShell) -> 自动写入用户 PATH
cd cline-session-finder
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

  </div>

  <div>
    <h3 class="text-emerald-300 font-bold mb-2">日常高频用法</h3>

```bash
# 1. 启动 k9s 风格 TUI（替代 cline history）
csf

# 2. 仅看当前目录 / 直接进入目录分组视图
csf .
csf dirs

# 3. 批量调用本机 cline CLI 生成真实摘要（增量缓存）
csf summarize -n 20

# 4. 界面内高频 k9s 命令
#    /关键词       实时过滤
#    :deep 报错    正文全文搜索
#    :idle / :fav  筛选活跃或收藏会话
#    s / r / f     就地总结 / 改名 / 收藏
#    Enter         自动 cd 并恢复会话
```

  </div>
</div>

---
layout: center
class: text-center
---

<div class="max-w-2xl mx-auto">
  <div class="mb-4">
    <span class="k9s-badge">Cline Session Finder · csf</span>
  </div>
  <h1 class="!text-4xl font-bold bg-gradient-to-r from-cyan-300 to-emerald-300 bg-clip-text text-transparent">
    让每一次回到历史会话，都只需 3 秒
  </h1>
  <p class="text-slate-300 mt-4 text-base leading-relaxed">
    真实语义摘要 · 按目录钻取 · k9s 极速全键盘 · 零依赖跨平台 · 严格只读保护
  </p>

  <div class="mt-8 k9s-card text-left text-xs text-slate-300 space-y-1.5">
    <div class="text-cyan-300 font-bold mb-1">后续可演进方向</div>
    <div>• 结合 Cline <code>TaskComplete</code> Hook，任务结束时自动异步写入摘要缓存</div>
    <div>• 支持多机同步 <code>summaries.json</code>，跨开发机共享标签与个人备注</div>
  </div>

  <p class="mt-8 text-slate-400 text-sm font-mono">
    github.com/acshameless/cline_web · cline-session-finder/
  </p>
</div>
