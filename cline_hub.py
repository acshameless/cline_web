#!/usr/bin/env python3
import argparse
import json
import os
import platform
import shutil
import socket
import sqlite3
import subprocess
import sys
import urllib.parse
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# ==========================================
# 1. 跨平台全量数据聚合引擎（只读，零删除保护）
# ==========================================

def get_cline_instance_dirs():
    """精确扫描 Linux 与 Windows 用户主目录下的 .cline 与 .cline-sr 等配置目录"""
    home = Path.home()
    instances = []
    seen = set()

    # 优先检查显式指定的 .cline 与 .cline-sr，同时自动探测其他 .cline* 实例
    candidates = [home / ".cline", home / ".cline-sr"]
    try:
        for p in sorted(home.iterdir()):
            if p.is_dir() and p.name.startswith(".cline"):
                candidates.append(p)
    except Exception:
        pass

    for base in candidates:
        if base.exists() and base.is_dir():
            resolved = str(base.resolve())
            if resolved not in seen:
                seen.add(resolved)
                instances.append(base)
    return instances


def get_vscode_tasks_dirs():
    """自动探测 Linux / Windows / WSL 下的 VS Code / Cursor Cline 插件任务目录"""
    dirs = []
    home = Path.home()
    candidates = [
        home / ".config/Code/User/globalStorage/saoudrizwan.claude-dev",
        home / ".config/Code - Insiders/User/globalStorage/saoudrizwan.claude-dev",
        home / ".config/Cursor/User/globalStorage/saoudrizwan.claude-dev",
        home / ".vscode-server/data/User/globalStorage/saoudrizwan.claude-dev",
    ]
    if os.name == "nt":
        for env_key in ("APPDATA", "LOCALAPPDATA"):
            base_env = os.environ.get(env_key)
            if base_env:
                base = Path(base_env)
                candidates.extend([
                    base / "Code/User/globalStorage/saoudrizwan.claude-dev",
                    base / "Code - Insiders/User/globalStorage/saoudrizwan.claude-dev",
                    base / "Cursor/User/globalStorage/saoudrizwan.claude-dev",
                ])

    seen = set()
    for p in candidates:
        if p.exists() and p.is_dir():
            rp = str(p.resolve())
            if rp not in seen:
                seen.add(rp)
                dirs.append(p)
    return dirs


def extract_text_safe(node, depth=0):
    """安全提取任意嵌套结构的文本，彻底避免 str.get 报错"""
    if depth > 8 or node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, (int, float, bool)):
        return str(node)
    if isinstance(node, list):
        parts = [extract_text_safe(item, depth + 1) for item in node]
        return "\n".join(p for p in parts if p.strip())
    if isinstance(node, dict):
        for key in ("text", "content", "message", "prompt", "output", "input"):
            if key in node and node[key] is not None:
                val = extract_text_safe(node[key], depth + 1)
                if val.strip():
                    return val
        try:
            return json.dumps(node, ensure_ascii=False)
        except Exception:
            return str(node)
    return str(node)


def read_sqlite_sessions_meta(db_path):
    """尝试从 data/db/sessions.db 读取元数据（只读模式）"""
    meta_map = {}
    if not db_path.exists():
        return meta_map
    try:
        uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [r[0] for r in cur.fetchall()]
        for tbl in tables:
            cur.execute(f"PRAGMA table_info({tbl})")
            cols = [c[1] for c in cur.fetchall()]
            id_col = next((c for c in cols if c in ("sessionId", "session_id", "id")), None)
            if not id_col:
                continue
            cur.execute(f"SELECT * FROM {tbl}")
            for row in cur.fetchall():
                rec = dict(zip(cols, row))
                sid = str(rec.get(id_col, ""))
                if sid:
                    meta_map[sid] = rec
        conn.close()
    except Exception:
        pass
    return meta_map


def load_all_sessions(limit=0):
    """聚合 .cline / .cline-sr 与 VS Code 插件的所有历史会话，limit=0 表示全量不限制"""
    sessions_by_key = {}
    is_win = os.name == "nt"
    cli_limit = str(limit) if limit > 0 else "999999"

    # 1) 直接扫描所有本地 .cline / .cline-sr 实例的 data/sessions 目录
    for inst_dir in get_cline_instance_dirs():
        inst_name = inst_dir.name  # 如 .cline 或 .cline-sr
        data_dir = inst_dir / "data"
        sessions_dir = data_dir / "sessions"
        db_meta = read_sqlite_sessions_meta(data_dir / "db" / "sessions.db")

        if sessions_dir.exists() and sessions_dir.is_dir():
            for s_folder in sessions_dir.iterdir():
                if not s_folder.is_dir():
                    continue
                sid = s_folder.name
                msg_file = s_folder / f"{sid}.messages.json"
                if not msg_file.exists():
                    json_files = list(s_folder.glob("*.json"))
                    msg_file = json_files[0] if json_files else None
                if not msg_file or not msg_file.exists():
                    continue

                mtime = datetime.fromtimestamp(msg_file.stat().st_mtime).isoformat()
                meta = db_meta.get(sid, {})
                title = ""
                cwd = meta.get("cwd") or meta.get("workspaceRoot") or meta.get("workspace_root") or ""

                if meta.get("metadata"):
                    try:
                        m_obj = json.loads(meta["metadata"]) if isinstance(meta["metadata"], str) else meta["metadata"]
                        if isinstance(m_obj, dict):
                            title = m_obj.get("title", "")
                    except Exception:
                        pass
                title = title or meta.get("title") or ""

                if not title:
                    try:
                        raw_msgs = json.loads(msg_file.read_text(encoding="utf-8", errors="ignore"))
                        if isinstance(raw_msgs, list):
                            for m in raw_msgs:
                                txt = extract_text_safe(m).strip()
                                if txt and not txt.startswith("<"):
                                    title = txt.splitlines()[0][:100]
                                    break
                    except Exception:
                        pass

                key = f"cli:{inst_name}:{sid}"
                sessions_by_key[key] = {
                    "id": sid,
                    "engine": "cli",
                    "sourceLabel": f"CLI ({inst_name})",
                    "instanceDir": str(inst_dir),
                    "dataDir": str(data_dir),
                    "title": title or f"CLI 会话 ({sid})",
                    "cwd": cwd,
                    "updatedAt": meta.get("updatedAt") or meta.get("updated_at") or mtime,
                    "status": meta.get("status") or "saved",
                    "messagesPath": str(msg_file),
                }

    # 2) 调用 cline history --json 补充动态运行时元数据（按 sessionId 合并丰富字段）
    try:
        res = subprocess.run(
            ["cline", "history", "--json", "--limit", cli_limit],
            capture_output=True, text=True, shell=is_win, encoding="utf-8", errors="ignore"
        )
        if res.returncode == 0 and res.stdout.strip():
            cli_data = json.loads(res.stdout)
            if isinstance(cli_data, list):
                for s in cli_data:
                    if not isinstance(s, dict) or s.get("isSubagent"):
                        continue
                    sid = s.get("sessionId", "")
                    if not sid:
                        continue
                    mpath = s.get("messagesPath", "")
                    inst_name = ".cline"
                    inst_dir = str(Path.home() / ".cline")
                    data_dir = str(Path.home() / ".cline" / "data")
                    if mpath:
                        mp = Path(mpath)
                        for parent in mp.parents:
                            if parent.name.startswith(".cline"):
                                inst_name = parent.name
                                inst_dir = str(parent)
                                data_dir = str(parent / "data")
                                break
                    key = f"cli:{inst_name}:{sid}"
                    existing = sessions_by_key.get(key, {})
                    sessions_by_key[key] = {
                        "id": sid,
                        "engine": "cli",
                        "sourceLabel": f"CLI ({inst_name})",
                        "instanceDir": existing.get("instanceDir") or inst_dir,
                        "dataDir": existing.get("dataDir") or data_dir,
                        "title": (s.get("metadata") or {}).get("title") or existing.get("title") or f"CLI 会话 ({sid})",
                        "cwd": s.get("cwd") or s.get("workspaceRoot") or existing.get("cwd") or "",
                        "updatedAt": s.get("updatedAt") or s.get("startedAt") or existing.get("updatedAt") or "",
                        "status": s.get("status") or existing.get("status") or "completed",
                        "messagesPath": mpath or existing.get("messagesPath") or "",
                    }
    except Exception:
        pass

    # 3) 扫描 VS Code / Cursor 插件历史（结合 state/taskHistory.json 与 tasks/ 目录）
    for storage_root in get_vscode_tasks_dirs():
        editor_name = "Cursor" if "Cursor" in str(storage_root) else "VS Code"
        history_index = {}
        hist_file = storage_root / "state" / "taskHistory.json"
        if hist_file.exists():
            try:
                raw_hist = json.loads(hist_file.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(raw_hist, list):
                    for item in raw_hist:
                        if isinstance(item, dict) and item.get("id"):
                            history_index[str(item["id"])] = item
            except Exception:
                pass

        tasks_dir = storage_root / "tasks"
        if tasks_dir.exists() and tasks_dir.is_dir():
            for task_dir in tasks_dir.iterdir():
                if not task_dir.is_dir():
                    continue
                tid = task_dir.name
                api_hist = task_dir / "api_conversation_history.json"
                ui_hist = task_dir / "ui_messages.json"
                target_file = api_hist if api_hist.exists() else (ui_hist if ui_hist.exists() else None)
                if not target_file:
                    continue

                idx_meta = history_index.get(tid, {})
                ts_val = idx_meta.get("ts")
                if isinstance(ts_val, (int, float)) and ts_val > 0:
                    updated_str = datetime.fromtimestamp(ts_val / 1000.0).isoformat()
                else:
                    updated_str = datetime.fromtimestamp(target_file.stat().st_mtime).isoformat()

                title = idx_meta.get("task") or ""
                cwd = idx_meta.get("cwd") or idx_meta.get("workspacePath") or ""

                if not title:
                    try:
                        raw = json.loads(target_file.read_text(encoding="utf-8", errors="ignore"))
                        if isinstance(raw, list):
                            for item in raw:
                                txt = extract_text_safe(item).strip()
                                if txt:
                                    title = txt.splitlines()[0][:100]
                                    break
                    except Exception:
                        pass

                key = f"vscode:{editor_name}:{tid}"
                sessions_by_key[key] = {
                    "id": tid,
                    "engine": "vscode",
                    "sourceLabel": f"{editor_name} 插件",
                    "instanceDir": str(storage_root),
                    "dataDir": str(storage_root),
                    "title": title or f"{editor_name} 任务 ({tid})",
                    "cwd": cwd,
                    "updatedAt": updated_str,
                    "status": "extension",
                    "messagesPath": str(target_file),
                }

    sessions = list(sessions_by_key.values())
    sessions.sort(key=lambda x: str(x.get("updatedAt", "")), reverse=True)
    if limit > 0:
        return sessions[:limit]
    return sessions


def load_session_messages(messages_path):
    """安全解析消息列表，完全兼容纯字符串元素与字典结构"""
    if not messages_path:
        return []
    p = Path(messages_path)
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
        if isinstance(raw, str):
            return [{"role": "message", "text": raw}]
        if isinstance(raw, dict):
            raw = raw.get("messages") or [raw]
        if not isinstance(raw, list):
            return [{"role": "message", "text": str(raw)}]

        result = []
        for m in raw:
            if isinstance(m, str):
                if m.strip():
                    result.append({"role": "message", "text": m})
            elif isinstance(m, dict):
                role = str(m.get("role") or m.get("type") or m.get("say") or m.get("ask") or "message")
                text = extract_text_safe(m)
                if text.strip():
                    result.append({"role": role, "text": text})
            else:
                txt = extract_text_safe(m)
                if txt.strip():
                    result.append({"role": "message", "text": txt})
        return result
    except Exception as e:
        return [{"role": "error", "text": f"读取消息失败: {e}"}]


# ==========================================
# 2. 跨平台动作执行器（Cline CLI / VS Code 插件）
# ==========================================

def open_in_vscode(cwd, session_id="", source_label=""):
    """打开对应工作目录并自动唤醒侧边栏 Cline 插件"""
    target_dir = cwd if (cwd and Path(cwd).exists()) else os.getcwd()
    is_win = os.name == "nt"
    editor_cmd = "cursor" if "Cursor" in source_label else "code"
    uri_scheme = "cursor" if editor_cmd == "cursor" else "vscode"
    cline_uri = f"{uri_scheme}://saoudrizwan.claude-dev"

    try:
        subprocess.Popen([editor_cmd, target_dir], shell=is_win)
        # 触发 URI 协议激活侧边栏 Cline 插件面板
        try:
            subprocess.Popen([editor_cmd, "--open-url", cline_uri], shell=is_win)
        except Exception:
            webbrowser.open(cline_uri)
        return True, f"已打开工作区 ({target_dir}) 并唤醒 Cline 插件侧边栏"
    except Exception as e:
        return False, f"启动 {editor_cmd} 失败（请确认已加入系统 PATH）: {e}"


def open_in_cline_cli(session_id, cwd, engine="cli", data_dir="", spawn_new_terminal=False):
    """在 Cline CLI 中恢复会话，自动注入对应的 CLINE_DATA_DIR 环境变量"""
    target_dir = cwd if (cwd and Path(cwd).exists()) else os.getcwd()
    cmd_str = f'cline --id "{session_id}"' if engine == "cli" else "cline"

    env = os.environ.copy()
    if data_dir and Path(data_dir).exists():
        env["CLINE_DATA_DIR"] = data_dir
        env["CLINE_DIR"] = str(Path(data_dir).parent)

    if not spawn_new_terminal:
        os.chdir(target_dir)
        subprocess.run(cmd_str, shell=True, env=env)
        return True, "会话已结束"

    sys_name = platform.system()
    try:
        if sys_name == "Windows":
            env_prefix = f'set "CLINE_DATA_DIR={data_dir}" && ' if data_dir else ""
            full_cmd = f'start cmd /k "cd /d "{target_dir}" && {env_prefix}{cmd_str}"'
            subprocess.Popen(full_cmd, shell=True)
        elif sys_name == "Darwin":
            env_prefix = f'CLINE_DATA_DIR="{data_dir}" ' if data_dir else ""
            # 修复 Python 3.10 f-string 引号冲突
            inner_cmd = f'cd "{target_dir}" && {env_prefix}{cmd_str}'
            escaped_inner = inner_cmd.replace('"', '\\"')
            script = f'tell application "Terminal" to do script "{escaped_inner}"'
            subprocess.Popen(["osascript", "-e", script])
        else:
            env_prefix = f'CLINE_DATA_DIR="{data_dir}" ' if data_dir else ""
            for term in ["gnome-terminal", "konsole", "xfce4-terminal", "alacritty", "kitty", "x-terminal-emulator"]:
                if shutil.which(term):
                    if term == "gnome-terminal":
                        subprocess.Popen(
                            [term, "--working-directory", target_dir, "--", "bash", "-c", f"{env_prefix}{cmd_str}; exec bash"]
                        )
                    else:
                        subprocess.Popen(
                            [term, "-e", f'bash -c \'cd "{target_dir}" && {env_prefix}{cmd_str}; exec bash\'']
                        )
                    return True, f"已通过 {term} 启动 Cline CLI"
            return False, f"未检测到图形终端，请手动执行: cd {target_dir} && {env_prefix}{cmd_str}"
        return True, f"已在新终端窗口启动: {cmd_str}"
    except Exception as e:
        return False, f"拉起终端失败: {e}"


# ==========================================
# 3. Terminal 模式（支持无限制 fzf 与纯 Python 降级）
# ==========================================

def run_tui(limit=0, use_fzf=True):
    sessions = load_all_sessions(limit=limit)
    if not sessions:
        print("未找到任何 .cline / .cline-sr 或 VS Code 插件历史会话。")
        return

    selected = None
    if use_fzf and shutil.which("fzf"):
        lines = []
        for idx, s in enumerate(sessions):
            date_str = str(s["updatedAt"])[:16].replace("T", " ")
            tag = f"[{s['sourceLabel']}]"
            clean_title = str(s["title"]).replace("\t", " ").replace("\n", " ")
            lines.append(f"{idx}\t{tag} {date_str}\t{s['cwd']}\t{clean_title}\t{s['id']}")

        fzf_input = "\n".join(lines)
        proc = subprocess.run(
            [
                "fzf", "--delimiter=\t", "--with-nth=2,3,4",
                "--header=全量会话检索 (无条数限制 | 零删除保护) | 输入关键词过滤 | 回车选择打开方式",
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
            if not kw or kw in s["title"].lower() or kw in s["cwd"].lower() or kw in s["id"].lower() or kw in s["sourceLabel"].lower()
        ]
        for i, s in enumerate(filtered[:80]):
            print(f"[{i}] [{s['sourceLabel']}] {str(s['updatedAt'])[:16]} | {s['cwd']} | {s['title'][:60]}")
        choice = input("\n输入序号选择会话 (q 退出): ").strip()
        if choice.isdigit() and int(choice) < len(filtered):
            selected = filtered[int(choice)]

    if not selected:
        return

    print("\n" + "=" * 64)
    print(f"已选会话: {selected['title']}")
    print(f"来源实例: {selected['sourceLabel']} | 会话 ID: {selected['id']}")
    print(f"工作目录: {selected['cwd'] or '(未记录目录)'}")
    print("=" * 64)
    print("请选择打开方式:")
    print("  [1] 使用 Cline CLI 恢复对话（自动匹配对应 .cline/.cline-sr 环境）")
    print("  [2] 使用 VS Code 打开对应目录并唤醒 Cline 插件")
    print("  [3] 在终端打印完整对话内容")
    print("  [0] 取消")
    act = input("请输入选项 [1/2/3/0]: ").strip()

    if act == "1":
        open_in_cline_cli(
            selected["id"], selected["cwd"], selected["engine"],
            data_dir=selected.get("dataDir", ""), spawn_new_terminal=False
        )
    elif act == "2":
        ok, msg = open_in_vscode(selected["cwd"], selected["id"], selected.get("sourceLabel", ""))
        print(msg)
    elif act == "3":
        for m in load_session_messages(selected["messagesPath"]):
            print(f"\n--- {m['role'].upper()} ---\n{m['text']}")


# ==========================================
# 4. Web Dashboard 模式（三栏工作台 UI）
# ==========================================

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>Cline Hub - 跨平台双端会话管理台</title>
<style>
  :root { --bg: #0b1120; --sidebar: #111827; --panel: #1e293b; --border: #2d3748; --text: #f8fafc; --muted: #94a3b8; --accent: #3b82f6; --green: #10b981; }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; background: var(--bg); color: var(--text); display: flex; height: 100vh; overflow: hidden; }
  .nav { width: 220px; background: var(--sidebar); border-right: 1px solid var(--border); padding: 18px 12px; display: flex; flex-direction: column; gap: 6px; }
  .brand { font-size: 17px; font-weight: 700; padding: 0 10px 14px; border-bottom: 1px solid var(--border); margin-bottom: 8px; display: flex; align-items: center; justify-content: space-between; }
  .nav-item { display: flex; justify-content: space-between; align-items: center; padding: 9px 12px; border-radius: 6px; cursor: pointer; font-size: 13px; color: var(--muted); transition: 0.15s; }
  .nav-item:hover { background: rgba(255,255,255,0.05); color: var(--text); }
  .nav-item.active { background: var(--accent); color: white; font-weight: 600; }
  .pill { background: rgba(0,0,0,0.25); padding: 2px 7px; border-radius: 10px; font-size: 11px; }
  .list-col { width: 390px; border-right: 1px solid var(--border); display: flex; flex-direction: column; background: #141c2f; }
  .search-wrap { padding: 14px; border-bottom: 1px solid var(--border); }
  .search-box { width: 100%; padding: 9px 12px; border-radius: 6px; border: 1px solid var(--border); background: var(--bg); color: var(--text); font-size: 13px; outline: none; }
  .search-box:focus { border-color: var(--accent); }
  .session-list { flex: 1; overflow-y: auto; }
  .session-item { padding: 14px 16px; border-bottom: 1px solid var(--border); cursor: pointer; transition: background 0.12s; }
  .session-item:hover, .session-item.active { background: #1e293b; }
  .session-item.active { border-left: 3px solid var(--accent); }
  .session-meta { display: flex; justify-content: space-between; align-items: center; font-size: 11px; color: var(--muted); margin-bottom: 6px; }
  .badge { padding: 2px 7px; border-radius: 4px; font-weight: 600; font-size: 11px; }
  .badge.cli { background: rgba(59, 130, 246, 0.2); color: #93c5fd; border: 1px solid rgba(59, 130, 246, 0.4); }
  .badge.vscode { background: rgba(16, 185, 129, 0.2); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.4); }
  .session-title { font-size: 13.5px; font-weight: 500; line-height: 1.45; margin-bottom: 5px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .session-cwd { font-size: 11.5px; color: var(--muted); font-family: ui-monospace, monospace; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .main { flex: 1; display: flex; flex-direction: column; overflow: hidden; }
  .toolbar { padding: 16px 24px; border-bottom: 1px solid var(--border); background: var(--sidebar); display: flex; justify-content: space-between; align-items: center; gap: 16px; }
  .toolbar-info h2 { font-size: 15px; margin-bottom: 4px; line-height: 1.4; }
  .toolbar-info p { font-size: 12px; color: var(--muted); font-family: ui-monospace, monospace; }
  .actions { display: flex; gap: 10px; flex-shrink: 0; }
  .btn { padding: 8px 14px; border-radius: 6px; border: none; font-size: 13px; font-weight: 600; cursor: pointer; color: white; transition: 0.15s; }
  .btn-cli { background: var(--accent); }
  .btn-cli:hover { background: #2563eb; }
  .btn-vsc { background: var(--green); }
  .btn-vsc:hover { background: #059669; }
  .btn-copy { background: #334155; }
  .btn-copy:hover { background: #475569; }
  .chat-view { flex: 1; overflow-y: auto; padding: 24px; display: flex; flex-direction: column; gap: 14px; }
  .msg { padding: 14px 18px; border-radius: 8px; background: var(--panel); border: 1px solid var(--border); max-width: 920px; }
  .msg.user { border-left: 3px solid var(--accent); background: #172338; }
  .msg-role { font-size: 11px; font-weight: 700; color: var(--accent); margin-bottom: 6px; text-transform: uppercase; letter-spacing: 0.5px; }
  .msg-text { font-size: 13.5px; line-height: 1.6; white-space: pre-wrap; word-break: break-word; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  .empty { margin: auto; color: var(--muted); font-size: 14px; text-align: center; }
  .toast { position: fixed; bottom: 20px; right: 20px; background: #10b981; color: white; padding: 10px 18px; border-radius: 6px; display: none; font-size: 13px; box-shadow: 0 6px 18px rgba(0,0,0,0.4); z-index: 99; }
</style>
</head>
<body>
  <div class="nav">
    <div class="brand"><span>Cline Hub</span><span style="font-size:11px;color:#10b981;">零删除保护</span></div>
    <div class="nav-item active" data-filter="all" onclick="setFilter('all', this)"><span>全部会话</span><span class="pill" id="cnt-all">0</span></div>
    <div class="nav-item" data-filter="cli" onclick="setFilter('cli', this)"><span>Cline CLI (.cline*)</span><span class="pill" id="cnt-cli">0</span></div>
    <div class="nav-item" data-filter="vscode" onclick="setFilter('vscode', this)"><span>VS Code / Cursor 插件</span><span class="pill" id="cnt-vsc">0</span></div>
  </div>
  <div class="list-col">
    <div class="search-wrap">
      <input id="search" class="search-box" placeholder="过滤标题/目录/ID，按回车全文搜对话内容...">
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
        <button class="btn btn-copy" onclick="copySessionId()">复制 ID</button>
        <button class="btn btn-cli" onclick="launch('cli')">▶ 在 Cline CLI 中打开</button>
        <button class="btn btn-vsc" onclick="launch('vscode')">❖ 在 VS Code 中打开</button>
      </div>
    </div>
    <div id="chat" class="chat-view"><div class="empty">← 请在左侧选择一个历史会话查看对话与双端打开选项</div></div>
  </div>
  <div id="toast" class="toast"></div>
<script>
let allSessions = [];
let currentFilter = 'all';
let selectedSession = null;

async function fetchSessions(deepQuery = '') {
  const res = await fetch('/api/sessions?q=' + encodeURIComponent(deepQuery));
  allSessions = await res.json();
  document.getElementById('cnt-all').innerText = allSessions.length;
  document.getElementById('cnt-cli').innerText = allSessions.filter(s => s.engine === 'cli').length;
  document.getElementById('cnt-vsc').innerText = allSessions.filter(s => s.engine === 'vscode').length;
  renderList();
}

function setFilter(filter, el) {
  document.querySelectorAll('.nav-item').forEach(n => n.classList.remove('active'));
  el.classList.add('active');
  currentFilter = filter;
  renderList();
}

function renderList() {
  const kw = document.getElementById('search').value.toLowerCase();
  const listEl = document.getElementById('list');
  const filtered = allSessions.filter(s => {
    if (currentFilter !== 'all' && s.engine !== currentFilter) return false;
    if (!kw) return true;
    return (s.title + ' ' + s.cwd + ' ' + s.id + ' ' + s.sourceLabel).toLowerCase().includes(kw) || s.deepMatched;
  });
  listEl.innerHTML = filtered.map((s, idx) => `
    <div class="session-item ${selectedSession && selectedSession.id === s.id && selectedSession.sourceLabel === s.sourceLabel ? 'active' : ''}" onclick='selectByIndex(${idx})'>
      <div class="session-meta">
        <span class="badge ${s.engine}">${escapeHtml(s.sourceLabel)}</span>
        <span>${escapeHtml((s.updatedAt || '').slice(0, 16).replace('T', ' '))}</span>
      </div>
      <div class="session-title">${escapeHtml(s.title)}</div>
      <div class="session-cwd">${escapeHtml(s.cwd || '无工作目录记录')}</div>
    </div>
  `).join('') || '<div class="empty" style="padding:40px;">未找到匹配的会话记录</div>';
  window._currentFiltered = filtered;
}

async function selectByIndex(idx) {
  const s = window._currentFiltered[idx];
  if (!s) return;
  selectedSession = s;
  renderList();
  document.getElementById('toolbar').style.display = 'flex';
  document.getElementById('detail-title').innerText = s.title;
  document.getElementById('detail-meta').innerText = `[${s.sourceLabel}] ID: ${s.id} | 目录: ${s.cwd || '未记录'}`;
  const chatEl = document.getElementById('chat');
  chatEl.innerHTML = '<div class="empty">正在读取对话内容...</div>';
  const res = await fetch('/api/messages?path=' + encodeURIComponent(s.messagesPath));
  const msgs = await res.json();
  chatEl.innerHTML = msgs.map(m => `
    <div class="msg ${m.role === 'user' ? 'user' : ''}">
      <div class="msg-role">${escapeHtml(m.role)}</div>
      <div class="msg-text">${escapeHtml(m.text)}</div>
    </div>
  `).join('') || '<div class="empty">该会话暂无可展示的文本消息</div>';
}

function copySessionId() {
  if (!selectedSession) return;
  navigator.clipboard.writeText(selectedSession.id);
  showToast('已复制 Session ID: ' + selectedSession.id);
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
  setTimeout(() => t.style.display = 'none', 4500);
}

function escapeHtml(str) {
  return String(str || '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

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
                    in_meta = deep_q in (s["title"] + s["cwd"] + s["id"] + s["sourceLabel"]).lower()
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
                ok, msg = open_in_vscode(s.get("cwd", ""), s.get("id", ""), s.get("sourceLabel", ""))
            else:
                ok, msg = open_in_cline_cli(
                    s.get("id", ""), s.get("cwd", ""), s.get("engine", "cli"),
                    data_dir=s.get("dataDir", ""), spawn_new_terminal=True
                )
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
    print("=" * 56)
    print("  Cline Hub Web Dashboard 已启动")
    print(f"  访问地址: {url}")
    print("  提示: 保持此窗口开启以维持服务，关闭窗口即退出")
    print("=" * 56)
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
