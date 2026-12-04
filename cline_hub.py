#!/usr/bin/env python3
import argparse
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import urllib.parse
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# ==========================================
# 1. 跨平台全量数据聚合引擎（只读，绝不清理）
# ==========================================

def get_vscode_tasks_dirs():
    """自动探测 Linux / Windows / WSL 下的 VS Code Cline 插件任务目录"""
    dirs = []
    home = Path.home()
    candidates = [
        home / ".config/Code/User/globalStorage/saoudrizwan.claude-dev/tasks",
        home / ".config/Code - Insiders/User/globalStorage/saoudrizwan.claude-dev/tasks",
        home / ".vscode-server/data/User/globalStorage/saoudrizwan.claude-dev/tasks",
    ]
    if os.name == "nt" and os.environ.get("APPDATA"):
        appdata = Path(os.environ["APPDATA"])
        candidates.extend([
            appdata / "Code/User/globalStorage/saoudrizwan.claude-dev/tasks",
            appdata / "Code - Insiders/User/globalStorage/saoudrizwan.claude-dev/tasks",
        ])
    for p in candidates:
        if p.exists() and p.is_dir():
            dirs.append(p)
    return dirs

def extract_message_text(msg):
    """兼容 CLI 与 VS Code 插件的各种消息结构"""
    if not isinstance(msg, dict):
        return str(msg)
    content = msg.get("content") or msg.get("text") or ""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(item.get("text") or item.get("content") or json.dumps(item, ensure_ascii=False))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return str(content)

def load_all_sessions(limit=0):
    """聚合 Cline CLI 与 VS Code 插件的所有历史会话，limit=0 表示不限制"""
    sessions = []
    is_win = os.name == "nt"
    cli_limit = str(limit) if limit > 0 else "999999"

    # 1) 读取 Cline CLI 历史
    try:
        res = subprocess.run(
            ["cline", "history", "--json", "--limit", cli_limit],
            capture_output=True, text=True, shell=is_win, encoding="utf-8", errors="ignore"
        )
        if res.returncode == 0 and res.stdout.strip():
            cli_data = json.loads(res.stdout)
            for s in cli_data:
                if s.get("isSubagent"):
                    continue
                sessions.append({
                    "id": s.get("sessionId", ""),
                    "engine": "cli",
                    "title": s.get("metadata", {}).get("title") or "无标题 CLI 会话",
                    "cwd": s.get("cwd") or s.get("workspaceRoot") or "",
                    "updatedAt": s.get("updatedAt") or s.get("startedAt") or "",
                    "status": s.get("status", "unknown"),
                    "messagesPath": s.get("messagesPath", ""),
                })
    except Exception:
        pass

    # 2) 读取 VS Code 插件历史
    for task_root in get_vscode_tasks_dirs():
        for task_dir in task_root.iterdir():
            if not task_dir.is_dir():
                continue
            api_hist = task_dir / "api_conversation_history.json"
            ui_hist = task_dir / "ui_messages.json"
            target_file = api_hist if api_hist.exists() else (ui_hist if ui_hist.exists() else None)
            if not target_file:
                continue

            mtime = datetime.fromtimestamp(target_file.stat().st_mtime).isoformat()
            title = f"VS Code 任务 ({task_dir.name})"
            cwd = ""
            try:
                raw = json.loads(target_file.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(raw, list) and len(raw) > 0:
                    first_text = extract_message_text(raw[0])
                    if first_text:
                        title = first_text.strip().splitlines()[0][:100]
            except Exception:
                pass

            sessions.append({
                "id": task_dir.name,
                "engine": "vscode",
                "title": title,
                "cwd": cwd,
                "updatedAt": mtime,
                "status": "vscode-task",
                "messagesPath": str(target_file),
            })

    sessions.sort(key=lambda x: x.get("updatedAt", ""), reverse=True)
    if limit > 0:
        return sessions[:limit]
    return sessions

def load_session_messages(messages_path):
    p = Path(messages_path)
    if not messages_path or not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
        result = []
        for m in data:
            role = m.get("role") or m.get("type") or "message"
            text = extract_message_text(m)
            if text.strip():
                result.append({"role": role, "text": text})
        return result
    except Exception as e:
        return [{"role": "error", "text": f"读取消息失败: {e}"}]

# ==========================================
# 2. 跨平台动作执行器（Cline CLI / VS Code）
# ==========================================

def open_in_vscode(cwd, session_id=""):
    """在 VS Code 中打开对应工作目录"""
    target_dir = cwd if (cwd and Path(cwd).exists()) else os.getcwd()
    is_win = os.name == "nt"
    try:
        subprocess.Popen(["code", target_dir], shell=is_win)
        return True, f"已在 VS Code 中打开目录: {target_dir}"
    except Exception as e:
        return False, f"启动 VS Code 失败（请确认 code 命令在 PATH 中）: {e}"

def open_in_cline_cli(session_id, cwd, engine="cli", spawn_new_terminal=False):
    """在 Cline CLI 中恢复会话"""
    target_dir = cwd if (cwd and Path(cwd).exists()) else os.getcwd()
    cmd_str = f'cline --id "{session_id}"' if engine == "cli" else "cline"

    if not spawn_new_terminal:
        os.chdir(target_dir)
        os.system(cmd_str)
        return True, "会话已结束"

    sys_name = platform.system()
    try:
        if sys_name == "Windows":
            full_cmd = f'start cmd /k "cd /d "{target_dir}" && {cmd_str}"'
            subprocess.Popen(full_cmd, shell=True)
        elif sys_name == "Darwin":
            script = f'tell application "Terminal" to do script "cd \'{target_dir}\' && {cmd_str}"'
            subprocess.Popen(["osascript", "-e", script])
        else:
            for term in ["gnome-terminal", "konsole", "xfce4-terminal", "alacritty", "kitty", "x-terminal-emulator"]:
                if shutil.which(term):
                    if term == "gnome-terminal":
                        subprocess.Popen([term, "--working-directory", target_dir, "--", "bash", "-c", f"{cmd_str}; exec bash"])
                    else:
                        subprocess.Popen([term, "-e", f"bash -c 'cd \"{target_dir}\" && {cmd_str}; exec bash'"])
                    return True, f"已通过 {term} 启动 Cline CLI"
            return False, f"未检测到图形终端，请手动执行: cd {target_dir} && {cmd_str}"
        return True, f"已在新终端窗口启动: {cmd_str}"
    except Exception as e:
        return False, f"拉起终端失败: {e}"

# ==========================================
# 3. Terminal 模式（支持无限制 fzf 与纯 Python 降级）
# ==========================================

def run_tui(limit=0, use_fzf=True):
    sessions = load_all_sessions(limit=limit)
    if not sessions:
        print("未找到任何 Cline 或 VS Code 历史会话。")
        return

    selected = None
    if use_fzf and shutil.which("fzf"):
        lines = []
        for idx, s in enumerate(sessions):
            date_str = s["updatedAt"][:16].replace("T", " ")
            tag = "[CLI]" if s["engine"] == "cli" else "[VSC]"
            clean_title = s["title"].replace("\t", " ").replace("\n", " ")
            lines.append(f"{idx}\t{tag} {date_str}\t{s['cwd']}\t{clean_title}\t{s['id']}")

        fzf_input = "\n".join(lines)
        proc = subprocess.run(
            [
                "fzf", "--delimiter=\t", "--with-nth=2,3,4",
                "--header=全量会话检索 (无条数限制) | 输入关键词过滤 | 回车选择打开方式",
                "--height=85%", "--layout=reverse", "--border"
            ],
            input=fzf_input, text=True, capture_output=True, encoding="utf-8"
        )
        if proc.returncode == 0 and proc.stdout.strip():
            sel_idx = int(proc.stdout.strip().split("\t")[0])
            selected = sessions[sel_idx]
    else:
        kw = input(f"共加载 {len(sessions)} 条历史会话。输入搜索关键词（直接回车显示全部）: ").strip().lower()
        filtered = [
            s for s in sessions
            if not kw or kw in s["title"].lower() or kw in s["cwd"].lower() or kw in s["id"].lower()
        ]
        for i, s in enumerate(filtered[:50]):
            print(f"[{i}] [{s['engine'].upper()}] {s['updatedAt'][:16]} | {s['cwd']} | {s['title'][:60]}")
        choice = input("\n输入序号选择会话 (q 退出): ").strip()
        if choice.isdigit() and int(choice) < len(filtered):
            selected = filtered[int(choice)]

    if not selected:
        return

    print("\n" + "=" * 60)
    print(f"已选会话: {selected['title']}")
    print(f"会话 ID : {selected['id']} ({selected['engine'].upper()})")
    print(f"工作目录: {selected['cwd'] or '(未记录目录)'}")
    print("=" * 60)
    print("请选择打开方式:")
    print("  [1] 使用 Cline CLI 恢复对话")
    print("  [2] 使用 VS Code 打开对应目录")
    print("  [3] 在终端打印完整对话内容")
    print("  [0] 取消")
    act = input("请输入选项 [1/2/3/0]: ").strip()

    if act == "1":
        open_in_cline_cli(selected["id"], selected["cwd"], selected["engine"], spawn_new_terminal=False)
    elif act == "2":
        ok, msg = open_in_vscode(selected["cwd"], selected["id"])
        print(msg)
    elif act == "3":
        for m in load_session_messages(selected["messagesPath"]):
            print(f"\n--- {m['role'].upper()} ---\n{m['text']}")

# ==========================================
# 4. Web Dashboard 模式（可视化双端管理台）
# ==========================================

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>Cline Hub - 跨平台会话管理台</title>
<style>
  :root { --bg: #0f172a; --panel: #1e293b; --border: #334155; --text: #f1f5f9; --muted: #94a3b8; --accent: #3b82f6; --green: #10b981; }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); display: flex; height: 100vh; overflow: hidden; }
  .sidebar { width: 420px; border-right: 1px solid var(--border); display: flex; flex-direction: column; background: var(--panel); }
  .header { padding: 16px; border-bottom: 1px solid var(--border); }
  .header h1 { font-size: 18px; margin-bottom: 10px; display: flex; justify-content: space-between; align-items: center; }
  .search-box { width: 100%; padding: 8px 12px; border-radius: 6px; border: 1px solid var(--border); background: var(--bg); color: var(--text); font-size: 14px; }
  .filters { display: flex; gap: 8px; margin-top: 10px; }
  .filter-btn { padding: 4px 10px; border-radius: 4px; border: 1px solid var(--border); background: transparent; color: var(--muted); cursor: pointer; font-size: 12px; }
  .filter-btn.active { background: var(--accent); color: white; border-color: var(--accent); }
  .session-list { flex: 1; overflow-y: auto; }
  .session-item { padding: 14px 16px; border-bottom: 1px solid var(--border); cursor: pointer; transition: background 0.15s; }
  .session-item:hover, .session-item.active { background: #283548; }
  .session-meta { display: flex; justify-content: space-between; font-size: 12px; color: var(--muted); margin-bottom: 6px; }
  .badge { padding: 2px 6px; border-radius: 4px; font-weight: bold; font-size: 11px; }
  .badge.cli { background: #1d4ed8; color: #dbeafe; }
  .badge.vscode { background: #047857; color: #d1fae5; }
  .session-title { font-size: 14px; font-weight: 500; line-height: 1.4; margin-bottom: 4px; word-break: break-word; }
  .session-cwd { font-size: 12px; color: var(--muted); font-family: monospace; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .main { flex: 1; display: flex; flex-direction: column; overflow: hidden; }
  .toolbar { padding: 16px 24px; border-bottom: 1px solid var(--border); background: var(--panel); display: flex; justify-content: space-between; align-items: center; gap: 16px; }
  .toolbar-info h2 { font-size: 16px; margin-bottom: 4px; }
  .toolbar-info p { font-size: 12px; color: var(--muted); font-family: monospace; }
  .actions { display: flex; gap: 10px; flex-shrink: 0; }
  .btn { padding: 8px 14px; border-radius: 6px; border: none; font-size: 13px; font-weight: 600; cursor: pointer; color: white; }
  .btn-cli { background: var(--accent); }
  .btn-cli:hover { background: #2563eb; }
  .btn-vsc { background: var(--green); }
  .btn-vsc:hover { background: #059669; }
  .chat-view { flex: 1; overflow-y: auto; padding: 24px; display: flex; flex-direction: column; gap: 16px; }
  .msg { padding: 14px 18px; border-radius: 8px; background: var(--panel); border: 1px solid var(--border); max-width: 900px; }
  .msg-role { font-size: 12px; font-weight: bold; color: var(--accent); margin-bottom: 8px; text-transform: uppercase; }
  .msg-text { font-size: 14px; line-height: 1.6; white-space: pre-wrap; word-break: break-word; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  .empty { margin: auto; color: var(--muted); font-size: 15px; }
  .toast { position: fixed; bottom: 20px; right: 20px; background: #10b981; color: white; padding: 10px 18px; border-radius: 6px; display: none; font-size: 14px; box-shadow: 0 4px 12px rgba(0,0,0,0.3); }
</style>
</head>
<body>
  <div class="sidebar">
    <div class="header">
      <h1><span>Cline Hub</span><span id="count" style="font-size:12px;color:#94a3b8;">加载中...</span></h1>
      <input id="search" class="search-box" placeholder="搜索标题、目录、ID 或对话正文（回车触发正文搜索）..." />
      <div class="filters">
        <button class="filter-btn active" data-filter="all">全部来源</button>
        <button class="filter-btn" data-filter="cli">Cline CLI</button>
        <button class="filter-btn" data-filter="vscode">VS Code 插件</button>
      </div>
    </div>
    <div id="list" class="session-list"></div>
  </div>
  <div class="main">
    <div id="toolbar" class="toolbar" style="display:none;">
      <div class="toolbar-info">
        <h2 id="detail-title"></h2>
        <p id="detail-meta"></p>
      </div>
      <div class="actions">
        <button class="btn btn-cli" onclick="launch('cli')">▶ 在 Cline CLI 中打开</button>
        <button class="btn btn-vsc" onclick="launch('vscode')">❖ 在 VS Code 中打开</button>
      </div>
    </div>
    <div id="chat" class="chat-view"><div class="empty">← 请在左侧选择一个历史会话查看详情与打开选项</div></div>
  </div>
  <div id="toast" class="toast"></div>

<script>
let allSessions = [];
let currentFilter = 'all';
let selectedSession = null;

async function fetchSessions(deepQuery = '') {
  document.getElementById('count').innerText = '加载中...';
  const res = await fetch('/api/sessions?q=' + encodeURIComponent(deepQuery));
  allSessions = await res.json();
  renderList();
}

function renderList() {
  const kw = document.getElementById('search').value.toLowerCase();
  const listEl = document.getElementById('list');
  const filtered = allSessions.filter(s => {
    if (currentFilter !== 'all' && s.engine !== currentFilter) return false;
    if (!kw) return true;
    return (s.title + ' ' + s.cwd + ' ' + s.id).toLowerCase().includes(kw) || s.deepMatched;
  });
  document.getElementById('count').innerText = `共 ${filtered.length} 条（零删除保护）`;
  listEl.innerHTML = filtered.map(s => `
    <div class="session-item ${selectedSession && selectedSession.id === s.id ? 'active' : ''}" onclick='selectSession(${JSON.stringify(s).replace(/'/g, "&#39;")})'>
      <div class="session-meta">
        <span class="badge ${s.engine}">${s.engine.toUpperCase()}</span>
        <span>${(s.updatedAt || '').slice(0, 16).replace('T', ' ')}</span>
      </div>
      <div class="session-title">${escapeHtml(s.title)}</div>
      <div class="session-cwd">${escapeHtml(s.cwd || '无工作目录记录')}</div>
    </div>
  `).join('');
}

async function selectSession(s) {
  selectedSession = s;
  renderList();
  document.getElementById('toolbar').style.display = 'flex';
  document.getElementById('detail-title').innerText = s.title;
  document.getElementById('detail-meta').innerText = `ID: ${s.id} | 目录: ${s.cwd || '未记录'}`;
  const chatEl = document.getElementById('chat');
  chatEl.innerHTML = '<div class="empty">正在读取对话内容...</div>';
  const res = await fetch('/api/messages?path=' + encodeURIComponent(s.messagesPath));
  const msgs = await res.json();
  chatEl.innerHTML = msgs.map(m => `
    <div class="msg">
      <div class="msg-role">${escapeHtml(m.role)}</div>
      <div class="msg-text">${escapeHtml(m.text)}</div>
    </div>
  `).join('') || '<div class="empty">该会话暂无可展示的文本消息</div>';
}

async function launch(target) {
  if (!selectedSession) return;
  const res = await fetch('/api/open', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target, session: selectedSession })
  });
  const data = await res.json();
  showToast(data.message);
}

function showToast(msg) {
  const t = document.getElementById('toast');
  t.innerText = msg;
  t.style.display = 'block';
  setTimeout(() => t.style.display = 'none', 4000);
}

function escapeHtml(str) {
  return (str || '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

document.querySelectorAll('.filter-btn').forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    currentFilter = btn.dataset.filter;
    renderList();
  };
});

document.getElementById('search').addEventListener('input', renderList);
document.getElementById('search').addEventListener('keydown', e => {
  if (e.key === 'Enter') fetchSessions(e.target.value);
});

fetchSessions();
</script>
</body>
</html>
"""

class HubRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/":
            body = DASHBOARD_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == "/api/sessions":
            deep_q = params.get("q", [""])[0].strip().lower()
            sessions = load_all_sessions(limit=0)
            if deep_q:
                matched_sessions = []
                for s in sessions:
                    in_meta = deep_q in (s["title"] + s["cwd"] + s["id"]).lower()
                    in_body = False
                    if not in_meta and s["messagesPath"] and Path(s["messagesPath"]).exists():
                        txt = Path(s["messagesPath"]).read_text(encoding="utf-8", errors="ignore").lower()
                        in_body = deep_q in txt
                    if in_meta or in_body:
                        s["deepMatched"] = in_body
                        matched_sessions.append(s)
                sessions = matched_sessions
            self._send_json(sessions)
        elif parsed.path == "/api/messages":
            mpath = params.get("path", [""])[0]
            self._send_json(load_session_messages(mpath))

    def do_POST(self):
        if self.path == "/api/open":
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            target = payload.get("target")
            s = payload.get("session", {})
            if target == "vscode":
                ok, msg = open_in_vscode(s.get("cwd", ""), s.get("id", ""))
            else:
                ok, msg = open_in_cline_cli(s.get("id", ""), s.get("cwd", ""), s.get("engine", "cli"), spawn_new_terminal=True)
            self._send_json({"ok": ok, "message": msg})

def is_port_in_use(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0

def run_web(port=8765, open_browser=True):
    url = f"http://127.0.0.1:{port}"
    if is_port_in_use(port):
        print(f"Cline Hub 已在运行中，正在打开 {url} ...")
        if open_browser:
            webbrowser.open(url)
        return

    server = HTTPServer(("127.0.0.1", port), HubRequestHandler)
    print("=" * 52)
    print("  Cline Hub Web Dashboard 已启动")
    print(f"  访问地址: {url}")
    print("  提示: 保持此窗口开启以维持服务，关闭窗口即退出")
    print("=" * 52)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止服务。")

# ==========================================
# 5. 双平台差异化默认入口
# ==========================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Cline Hub - 跨平台双端会话管理软件（Windows 默认 Web，Linux 默认 Terminal UI）"
    )
    sub = parser.add_subparsers(dest="mode", help="显式指定运行模式（可选）")

    tui_p = sub.add_parser("tui", help="启动 Terminal 终端交互模式")
    tui_p.add_argument("--limit", type=int, default=0, help="限制加载条数（默认 0 表示无限制全量加载）")
    tui_p.add_argument("--no-fzf", action="store_true", help="禁用 fzf，强制使用内置纯文本交互菜单")

    web_p = sub.add_parser("web", help="启动 Web Dashboard 可视化管理台")
    web_p.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    web_p.add_argument("--no-browser", action="store_true", help="启动时不自动弹出浏览器")

    args = parser.parse_args()

    # 若未显式指定模式：Windows 默认启动 Web Dashboard，Linux/macOS 默认启动 Terminal UI
    mode = args.mode
    if not mode:
        mode = "web" if os.name == "nt" else "tui"

    if mode == "web":
        port = getattr(args, "port", 8765)
        no_browser = getattr(args, "no_browser", False)
        run_web(port=port, open_browser=not no_browser)
    else:
        limit = getattr(args, "limit", 0)
        no_fzf = getattr(args, "no_fzf", False)
        run_tui(limit=limit, use_fzf=not no_fzf)
