#!/usr/bin/env python3
import argparse
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# ==========================================
# 1. 跨平台全量数据聚合引擎（只读，零删除保护）
# ==========================================

def get_vscode_storage_roots():
    """自动探测 Linux / Windows / WSL 下的 VS Code / Cursor Cline 插件存储根目录"""
    roots = []
    home = Path.home()
    candidates = [
        home / ".config/Code/User/globalStorage/saoudrizwan.claude-dev",
        home / ".config/Code - Insiders/User/globalStorage/saoudrizwan.claude-dev",
        home / ".config/Cursor/User/globalStorage/saoudrizwan.claude-dev",
        home / ".vscode-server/data/User/globalStorage/saoudrizwan.claude-dev",
    ]
    if os.name == "nt":
        for env_key in ["APPDATA", "LOCALAPPDATA"]:
            base = os.environ.get(env_key)
            if base:
                p = Path(base)
                candidates.extend([
                    p / "Code/User/globalStorage/saoudrizwan.claude-dev",
                    p / "Code - Insiders/User/globalStorage/saoudrizwan.claude-dev",
                    p / "Cursor/User/globalStorage/saoudrizwan.claude-dev",
                ])
        candidates.append(home / "AppData/Roaming/Code/User/globalStorage/saoudrizwan.claude-dev")

    seen = set()
    for c in candidates:
        try:
            resolved = c.resolve()
            if resolved not in seen and resolved.exists() and resolved.is_dir():
                seen.add(resolved)
                roots.append(resolved)
        except Exception:
            pass
    return roots

def get_cline_cli_dirs():
    """探测 Cline CLI 数据目录（支持自定义环境变量 CLINE_DATA_DIR / CLINE_DIR）"""
    dirs = []
    for env_key in ["CLINE_DATA_DIR", "CLINE_DIR"]:
        val = os.environ.get(env_key)
        if val:
            p = Path(val)
            if (p / "sessions").exists():
                dirs.append(p / "sessions")
            elif p.exists():
                dirs.append(p)
    default_dir = Path.home() / ".cline/data/sessions"
    if default_dir.exists() and default_dir not in dirs:
        dirs.append(default_dir)
    alt_dir = Path("/home/.clinedata/sessions")
    if alt_dir.exists() and alt_dir not in dirs:
        dirs.append(alt_dir)
    return dirs

def extract_text_safe(obj):
    """安全提取任意嵌套结构中的文本，彻底避免 'str' object has no attribute 'get'"""
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, (int, float, bool)):
        return str(obj)
    if isinstance(obj, list):
        parts = [extract_text_safe(item) for item in obj]
        return "\n".join([p for p in parts if p.strip()])
    if isinstance(obj, dict):
        if "text" in obj and isinstance(obj["text"], str):
            return obj["text"]
        if "content" in obj:
            return extract_text_safe(obj["content"])
        if "message" in obj:
            return extract_text_safe(obj["message"])
        if "say" in obj and isinstance(obj["say"], str):
            return f"[{obj['say']}] {extract_text_safe(obj.get('text', ''))}"
        if "ask" in obj and isinstance(obj["ask"], str):
            return f"[ASK: {obj['ask']}] {extract_text_safe(obj.get('text', ''))}"
        return json.dumps(obj, ensure_ascii=False, indent=2)
    return str(obj)

def load_all_sessions(limit=0):
    """聚合 Cline CLI 与 VS Code 插件的所有历史会话"""
    sessions = []
    seen_ids = set()
    is_win = os.name == "nt"
    cli_limit = str(limit) if limit > 0 else "999999"

    # 1) 读取 Cline CLI 历史（优先通过 CLI 命令获取）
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
                    sid = str(s.get("sessionId") or s.get("id") or "")
                    if not sid or sid in seen_ids:
                        continue
                    seen_ids.add(sid)
                    meta = s.get("metadata") if isinstance(s.get("metadata"), dict) else {}
                    sessions.append({
                        "id": sid,
                        "engine": "cli",
                        "engineLabel": "Cline CLI",
                        "title": meta.get("title") or s.get("title") or "无标题 CLI 会话",
                        "cwd": s.get("cwd") or s.get("workspaceRoot") or "",
                        "updatedAt": s.get("updatedAt") or s.get("startedAt") or "",
                        "status": s.get("status", "completed"),
                        "messagesPath": s.get("messagesPath") or "",
                    })
    except Exception:
        pass

    # 1.5) 离线兜底扫描 CLI 本地目录（防止未安装全局 cline 命令时漏掉）
    for s_root in get_cline_cli_dirs():
        for s_dir in s_root.iterdir():
            if not s_dir.is_dir():
                continue
            sid = s_dir.name
            if sid in seen_ids:
                continue
            msg_file = s_dir / f"{sid}.messages.json"
            if msg_file.exists():
                seen_ids.add(sid)
                mtime = datetime.fromtimestamp(msg_file.stat().st_mtime).isoformat()
                sessions.append({
                    "id": sid,
                    "engine": "cli",
                    "engineLabel": "Cline CLI",
                    "title": f"CLI 会话 ({sid})",
                    "cwd": "",
                    "updatedAt": mtime,
                    "status": "local",
                    "messagesPath": str(msg_file),
                })

    # 2) 读取 VS Code / Cursor 插件历史（结合 state/taskHistory.json 与 tasks/ 目录）
    for root in get_vscode_storage_roots():
        editor_name = "Cursor 插件" if "Cursor" in str(root) else "VS Code 插件"
        history_index = {}
        state_file = root / "state/taskHistory.json"
        if state_file.exists():
            try:
                raw_idx = json.loads(state_file.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(raw_idx, list):
                    for item in raw_idx:
                        if isinstance(item, dict) and item.get("id"):
                            history_index[str(item["id"])] = item
            except Exception:
                pass

        tasks_dir = root / "tasks"
        if not tasks_dir.exists():
            continue

        for task_dir in tasks_dir.iterdir():
            if not task_dir.is_dir():
                continue
            tid = task_dir.name
            unique_key = f"vscode_{tid}"
            if unique_key in seen_ids:
                continue
            seen_ids.add(unique_key)

            api_hist = task_dir / "api_conversation_history.json"
            ui_hist = task_dir / "ui_messages.json"
            target_file = api_hist if api_hist.exists() else (ui_hist if ui_hist.exists() else None)
            if not target_file:
                continue

            idx_meta = history_index.get(tid, {})
            ts_val = idx_meta.get("ts")
            if isinstance(ts_val, (int, float)):
                dt_str = datetime.fromtimestamp(ts_val / 1000.0 if ts_val > 1e11 else ts_val).isoformat()
            else:
                dt_str = datetime.fromtimestamp(target_file.stat().st_mtime).isoformat()

            title = idx_meta.get("task") or ""
            cwd = idx_meta.get("cwd") or idx_meta.get("workspacePath") or ""

            if not title:
                try:
                    raw = json.loads(target_file.read_text(encoding="utf-8", errors="ignore"))
                    if isinstance(raw, list) and len(raw) > 0:
                        first_txt = extract_text_safe(raw[0]).strip()
                        if first_txt:
                            title = first_txt.splitlines()[0][:120]
                except Exception:
                    pass

            sessions.append({
                "id": tid,
                "engine": "vscode",
                "engineLabel": editor_name,
                "title": title or f"{editor_name}任务 ({tid})",
                "cwd": cwd,
                "updatedAt": dt_str,
                "status": "vscode-task",
                "messagesPath": str(target_file),
            })

    sessions.sort(key=lambda x: str(x.get("updatedAt", "")), reverse=True)
    if limit > 0:
        return sessions[:limit]
    return sessions

def load_session_messages(messages_path):
    """安全解析消息文件，兼容字典、纯字符串、嵌套数组等多种格式"""
    if not messages_path:
        return []
    p = Path(messages_path)
    if not p.exists():
        return [{"role": "system", "text": f"文件不存在: {messages_path}"}]
    try:
        raw_text = p.read_text(encoding="utf-8", errors="ignore").strip()
        if not raw_text:
            return []
        data = json.loads(raw_text)

        if isinstance(data, dict):
            data = data.get("messages") or data.get("history") or [data]
        if not isinstance(data, list):
            return [{"role": "raw", "text": str(data)}]

        result = []
        for idx, item in enumerate(data):
            if isinstance(item, str):
                if item.strip():
                    result.append({"role": "message", "text": item})
            elif isinstance(item, dict):
                role = item.get("role") or item.get("type") or item.get("say") or "message"
                text = extract_text_safe(item)
                if text.strip():
                    result.append({"role": str(role), "text": text})
            else:
                text = extract_text_safe(item)
                if text.strip():
                    result.append({"role": f"item-{idx}", "text": text})
        return result
    except Exception as e:
        return [{"role": "error", "text": f"解析消息异常: {e}"}]

# ==========================================
# 2. 跨平台动作执行器（Cline CLI / VS Code 激活）
# ==========================================

def open_in_vscode(cwd, session_id="", title=""):
    """在 VS Code 中打开工作目录，并通过 URI 协议自动激活侧边栏 Cline 插件"""
    target_dir = cwd if (cwd and Path(cwd).exists()) else os.getcwd()
    is_win = os.name == "nt"
    try:
        subprocess.Popen(["code", target_dir], shell=is_win)
        time.sleep(0.6)
        subprocess.Popen(["code", "--open-url", "vscode://saoudrizwan.claude-dev"], shell=is_win)
        return True, f"已打开目录 {target_dir} 并自动唤醒 VS Code Cline 插件面板"
    except Exception as e:
        return False, f"启动 VS Code 失败（请确认 code 命令在系统 PATH 中）: {e}"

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
            script = f'tell application "Terminal" to do script "cd '{target_dir}' && {cmd_str}"'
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
# 3. 跨平台原生全屏交互式 TUI（Linux + Windows 通用）
# ==========================================

def run_native_tui(sessions):
    """零外部依赖的跨平台全屏方向键 TUI（支持 Windows CMD/PowerShell 与 Linux 终端）"""
    if os.name == "nt":
        os.system("")  # 激活 Windows 10/11 控制台 ANSI 转义序列

    query = ""
    cursor = 0
    offset = 0

    def get_key():
        if os.name == "nt":
            import msvcrt
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                ch2 = msvcrt.getwch()
                return {"H": "UP", "P": "DOWN", "K": "LEFT", "M": "RIGHT"}.get(ch2, "")
            if ch == "\r":
                return "ENTER"
            if ch == "\x1b":
                return "ESC"
            if ch == "\x08":
                return "BACKSPACE"
            if ch == "\x03":
                raise KeyboardInterrupt
            return ch
        else:
            import termios
            import tty
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
                ch = sys.stdin.read(1)
                if ch == "\x1b":
                    ch2 = sys.stdin.read(1)
                    if ch2 == "[":
                        ch3 = sys.stdin.read(1)
                        return {"A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT"}.get(ch3, "ESC")
                    return "ESC"
                if ch in ("\r", "\n"):
                    return "ENTER"
                if ch in ("\x7f", "\x08"):
                    return "BACKSPACE"
                if ch == "\x03":
                    raise KeyboardInterrupt
                return ch
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)

    while True:
        kw = query.lower()
        filtered = [
            s for s in sessions
            if not kw or kw in s["title"].lower() or kw in s["cwd"].lower() or kw in s["id"].lower() or kw in s["engineLabel"].lower()
        ]
        if cursor >= len(filtered):
            cursor = max(0, len(filtered) - 1)
        if cursor < offset:
            offset = cursor

        cols, rows = shutil.get_terminal_size((110, 28))
        list_height = max(8, rows - 9)
        if cursor >= offset + list_height:
            offset = cursor - list_height + 1

        sys.stdout.write("\033[2J\033[H")
        header = f" Cline Hub TUI | 共 {len(filtered)}/{len(sessions)} 条 (零删除保护) | ↑↓选择 Enter打开 Esc退出"
        sys.stdout.write(f"\033[1;44;37m{header.ljust(cols)[:cols]}\033[0m\n")
        sys.stdout.write(f" 搜索过滤 > \033[1;33m{query}\033[0m_\n")
        sys.stdout.write("-" * cols + "\n")

        if not filtered:
            sys.stdout.write("  (无匹配会话，按 Backspace 修改搜索词)\n")
        else:
            for i in range(offset, min(len(filtered), offset + list_height)):
                s = filtered[i]
                tag = "[CLI]" if s["engine"] == "cli" else "[VSC]"
                dt = str(s["updatedAt"])[:16].replace("T", " ")
                cwd_short = (s["cwd"] or "-")[-28:]
                title_clean = s["title"].replace("\n", " ").replace("\r", "")
                line = f" {tag} {dt} | {cwd_short:<28} | {title_clean}"
                line = line[:cols - 1]
                if i == cursor:
                    sys.stdout.write(f"\033[1;46;30m>{line.ljust(cols - 1)}\033[0m\n")
                else:
                    sys.stdout.write(f" {line}\n")

        sys.stdout.write("-" * cols + "\n")
        if filtered:
            cur_s = filtered[cursor]
            sys.stdout.write(f" 选中 ID: \033[36m{cur_s['id']}\033[0m | 来源: {cur_s['engineLabel']} | 目录: {cur_s['cwd'] or '无'}\n")
        sys.stdout.flush()

        try:
            key = get_key()
        except KeyboardInterrupt:
            sys.stdout.write("\033[2J\033[H")
            return

        if key == "UP":
            cursor = max(0, cursor - 1)
        elif key == "DOWN":
            cursor = min(len(filtered) - 1, cursor + 1)
        elif key == "BACKSPACE":
            query = query[:-1]
            cursor = 0
            offset = 0
        elif key == "ESC":
            if query:
                query = ""
                cursor = 0
                offset = 0
            else:
                sys.stdout.write("\033[2J\033[H")
                return
        elif key == "ENTER" and filtered:
            sys.stdout.write("\033[2J\033[H")
            return filtered[cursor]
        elif len(key) == 1 and key.isprintable():
            query += key
            cursor = 0
            offset = 0

def run_tui(limit=0, use_fzf=True):
    sessions = load_all_sessions(limit=limit)
    if not sessions:
        print("未找到任何 Cline CLI 或 VS Code 插件历史会话。")
        return

    selected = None
    if use_fzf and shutil.which("fzf"):
        lines = []
        for idx, s in enumerate(sessions):
            date_str = str(s["updatedAt"])[:16].replace("T", " ")
            tag = "[CLI]" if s["engine"] == "cli" else "[VSC]"
            clean_title = s["title"].replace("\t", " ").replace("\n", " ")
            lines.append(f"{idx}\t{tag} {date_str}\t{s['cwd']}\t{clean_title}\t{s['id']}")

        proc = subprocess.run(
            [
                "fzf", "--delimiter=\t", "--with-nth=2,3,4",
                "--header=全量会话检索 (无条数限制) | 输入关键词过滤 | 回车选择打开方式",
                "--height=85%", "--layout=reverse", "--border"
            ],
            input="\n".join(lines), text=True, capture_output=True, encoding="utf-8"
        )
        if proc.returncode == 0 and proc.stdout.strip():
            sel_idx = int(proc.stdout.strip().split("\t")[0])
            selected = sessions[sel_idx]
    else:
        selected = run_native_tui(sessions)

    if not selected:
        return

    print("\n" + "=" * 64)
    print(f"已选会话: {selected['title']}")
    print(f"会话来源: {selected['engineLabel']} (ID: {selected['id']})")
    print(f"工作目录: {selected['cwd'] or '(未记录目录)'}")
    print("=" * 64)
    print("请选择操作:")
    print("  [1] 使用 Cline CLI 恢复对话")
    print("  [2] 使用 VS Code 打开目录并激活 Cline 插件")
    print("  [3] 在终端打印完整对话内容")
    print("  [0] 退出")
    act = input("请输入选项 [1/2/3/0]: ").strip()

    if act == "1":
        open_in_cline_cli(selected["id"], selected["cwd"], selected["engine"], spawn_new_terminal=False)
    elif act == "2":
        ok, msg = open_in_vscode(selected["cwd"], selected["id"], selected["title"])
        print(msg)
    elif act == "3":
        for m in load_session_messages(selected["messagesPath"]):
            print(f"\n--- {m['role'].upper()} ---\n{m['text']}")

# ==========================================
# 4. Web Dashboard 模式（UI/UX 专家重构三栏工作台）
# ==========================================

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>Cline Hub - 跨平台双端会话工作台</title>
<style>
  :root {
    --bg-app: #090d16; --bg-nav: #0f1623; --bg-list: #131b2b; --bg-card: #1a2438;
    --bg-hover: #212e47; --border: #26334d; --text-main: #f8fafc; --text-sub: #94a3b8;
    --cli-color: #3b82f6; --cli-bg: rgba(59, 130, 246, 0.15);
    --vsc-color: #10b981; --vsc-bg: rgba(16, 185, 129, 0.15);
    --accent: #6366f1;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg-app); color: var(--text-main); display: flex; height: 100vh; overflow: hidden; }

  /* 第一栏：左侧导航与来源统计 */
  .nav-rail { width: 230px; background: var(--bg-nav); border-right: 1px solid var(--border); display: flex; flex-direction: column; padding: 20px 14px; flex-shrink: 0; }
  .brand { display: flex; align-items: center; gap: 10px; font-size: 17px; font-weight: 700; padding: 0 8px 20px; border-bottom: 1px solid var(--border); margin-bottom: 16px; }
  .brand-dot { width: 10px; height: 10px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 10px var(--accent); }
  .nav-group-title { font-size: 11px; font-weight: 600; color: var(--text-sub); text-transform: uppercase; letter-spacing: 0.05em; padding: 8px 10px; }
  .nav-item { display: flex; justify-content: space-between; align-items: center; padding: 9px 12px; border-radius: 8px; cursor: pointer; font-size: 13px; color: var(--text-sub); transition: all 0.15s; margin-bottom: 4px; }
  .nav-item:hover { background: var(--bg-hover); color: var(--text-main); }
  .nav-item.active { background: var(--accent); color: #fff; font-weight: 600; }
  .nav-count { font-size: 11px; padding: 2px 7px; border-radius: 10px; background: rgba(255,255,255,0.1); }
  .dir-list { flex: 1; overflow-y: auto; margin-top: 8px; }
  .dir-item { font-size: 12px; font-family: monospace; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; padding: 7px 10px; border-radius: 6px; color: var(--text-sub); cursor: pointer; }
  .dir-item:hover, .dir-item.active { background: var(--bg-card); color: var(--text-main); }
  .safe-badge { margin-top: auto; padding: 10px; border-radius: 8px; background: rgba(16, 185, 129, 0.08); border: 1px solid rgba(16, 185, 129, 0.25); font-size: 11px; color: #6ee7b7; line-height: 1.4; }

  /* 第二栏：会话列表流 */
  .list-pane { width: 380px; background: var(--bg-list); border-right: 1px solid var(--border); display: flex; flex-direction: column; flex-shrink: 0; }
  .search-header { padding: 16px; border-bottom: 1px solid var(--border); }
  .search-input { width: 100%; padding: 10px 14px; border-radius: 8px; border: 1px solid var(--border); background: var(--bg-app); color: var(--text-main); font-size: 13px; outline: none; }
  .search-input:focus { border-color: var(--accent); }
  .search-tip { font-size: 11px; color: var(--text-sub); margin-top: 6px; display: flex; justify-content: space-between; }
  .session-scroll { flex: 1; overflow-y: auto; padding: 10px; display: flex; flex-direction: column; gap: 8px; }
  .s-card { padding: 12px 14px; border-radius: 10px; background: var(--bg-card); border: 1px solid transparent; cursor: pointer; transition: all 0.15s; }
  .s-card:hover { background: var(--bg-hover); }
  .s-card.active { border-color: var(--accent); background: #1e2942; }
  .s-top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }
  .tag { font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 5px; }
  .tag.cli { color: var(--cli-color); background: var(--cli-bg); }
  .tag.vscode { color: var(--vsc-color); background: var(--vsc-bg); }
  .s-time { font-size: 11px; color: var(--text-sub); }
  .s-title { font-size: 13.5px; font-weight: 500; line-height: 1.45; margin-bottom: 6px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .s-cwd { font-size: 11.5px; color: var(--text-sub); font-family: monospace; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

  /* 第三栏：详情与操作工作区 */
  .detail-pane { flex: 1; display: flex; flex-direction: column; background: var(--bg-app); overflow: hidden; }
  .detail-header { padding: 18px 28px; background: var(--bg-nav); border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; gap: 20px; }
  .detail-meta h2 { font-size: 16px; font-weight: 600; margin-bottom: 6px; line-height: 1.4; }
  .meta-pills { display: flex; flex-wrap: wrap; gap: 10px; font-size: 12px; color: var(--text-sub); font-family: monospace; }
  .action-group { display: flex; gap: 10px; flex-shrink: 0; }
  .btn { padding: 9px 16px; border-radius: 8px; border: none; font-size: 13px; font-weight: 600; cursor: pointer; display: flex; align-items: center; gap: 6px; transition: opacity 0.15s; color: #fff; }
  .btn:hover { opacity: 0.9; }
  .btn-cli { background: var(--cli-color); }
  .btn-vsc { background: var(--vsc-color); }
  .btn-copy { background: var(--bg-card); border: 1px solid var(--border); color: var(--text-main); }

  .chat-stream { flex: 1; overflow-y: auto; padding: 28px; display: flex; flex-direction: column; gap: 18px; }
  .msg-box { padding: 16px 20px; border-radius: 12px; background: var(--bg-nav); border: 1px solid var(--border); max-width: 920px; }
  .msg-box.user { border-left: 4px solid var(--accent); background: #131c31; }
  .msg-box.assistant { border-left: 4px solid var(--vsc-color); }
  .msg-head { display: flex; justify-content: space-between; font-size: 11.5px; font-weight: 700; color: var(--text-sub); margin-bottom: 10px; text-transform: uppercase; }
  .msg-body { font-size: 13.5px; line-height: 1.65; white-space: pre-wrap; word-break: break-word; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; color: #e2e8f0; }
  .empty-state { margin: auto; text-align: center; color: var(--text-sub); }
  .empty-state h3 { font-size: 16px; color: var(--text-main); margin-bottom: 8px; }
  .toast { position: fixed; bottom: 24px; right: 24px; background: #10b981; color: #fff; padding: 12px 20px; border-radius: 8px; font-size: 13px; font-weight: 500; box-shadow: 0 10px 25px rgba(0,0,0,0.4); display: none; z-index: 99; }
</style>
</head>
<body>
  <aside class="nav-rail">
    <div class="brand"><span class="brand-dot"></span><span>Cline Hub</span></div>
    <div class="nav-group-title">会话来源</div>
    <div class="nav-item active" data-engine="all" onclick="setEngine('all', this)">
      <span>全部会话</span><span id="cnt-all" class="nav-count">0</span>
    </div>
    <div class="nav-item" data-engine="cli" onclick="setEngine('cli', this)">
      <span>Cline CLI</span><span id="cnt-cli" class="nav-count">0</span>
    </div>
    <div class="nav-item" data-engine="vscode" onclick="setEngine('vscode', this)">
      <span>VS Code 插件</span><span id="cnt-vsc" class="nav-count">0</span>
    </div>

    <div class="nav-group-title" style="margin-top:16px;">按工作目录筛选</div>
    <div id="dir-list" class="dir-list"></div>

    <div class="safe-badge">
      🛡 零删除策略已启用<br>所有历史会话均受只读保护
    </div>
  </aside>

  <section class="list-pane">
    <div class="search-header">
      <input id="search" class="search-input" placeholder="过滤标题/目录/ID，按回车搜对话正文..." />
      <div class="search-tip">
        <span id="filter-status">显示全部</span>
        <span>Enter 穿透全文检索</span>
      </div>
    </div>
    <div id="session-list" class="session-scroll"></div>
  </section>

  <main class="detail-pane">
    <div id="detail-header" class="detail-header" style="display:none;">
      <div class="detail-meta">
        <h2 id="d-title"></h2>
        <div class="meta-pills">
          <span id="d-engine"></span>
          <span id="d-id"></span>
          <span id="d-cwd"></span>
        </div>
      </div>
      <div class="action-group">
        <button class="btn btn-copy" onclick="copySessionInfo()">📋 复制ID/首句</button>
        <button class="btn btn-cli" onclick="openTarget('cli')">▶ Cline CLI 打开</button>
        <button class="btn btn-vsc" onclick="openTarget('vscode')">❖ VS Code 插件打开</button>
      </div>
    </div>
    <div id="chat-stream" class="chat-stream">
      <div class="empty-state">
        <h3>选择一个历史会话</h3>
        <p>支持在 Cline CLI 与 VS Code 插件之间自由检索并一键拉起环境</p>
      </div>
    </div>
  </main>

  <div id="toast" class="toast"></div>

<script>
let allSessions = [];
let engineFilter = 'all';
let dirFilter = '';
let activeSession = null;

async function loadSessions(deepQuery = '') {
  document.getElementById('filter-status').innerText = '正在扫描双端会话...';
  const res = await fetch('/api/sessions?q=' + encodeURIComponent(deepQuery));
  allSessions = await res.json();
  updateCountsAndDirs();
  renderList();
}

function updateCountsAndDirs() {
  const cliCount = allSessions.filter(s => s.engine === 'cli').length;
  const vscCount = allSessions.filter(s => s.engine === 'vscode').length;
  document.getElementById('cnt-all').innerText = allSessions.length;
  document.getElementById('cnt-cli').innerText = cliCount;
  document.getElementById('cnt-vsc').innerText = vscCount;

  const dirs = [...new Set(allSessions.map(s => s.cwd).filter(Boolean))];
  const dirEl = document.getElementById('dir-list');
  dirEl.innerHTML = `<div class="dir-item ${dirFilter === '' ? 'active' : ''}" onclick="setDir('')">📁 全部目录 (${dirs.length})</div>` +
    dirs.map(d => `<div class="dir-item ${dirFilter === d ? 'active' : ''}" title="${escapeHtml(d)}" onclick='setDir(${JSON.stringify(d)})'>📂 ${escapeHtml(d.split(/[\\/]/).pop() || d)}</div>`).join('');
}

function setEngine(eng, el) {
  engineFilter = eng;
  document.querySelectorAll('.nav-item').forEach(n => n.classList.remove('active'));
  el.classList.add('active');
  renderList();
}

function setDir(d) {
  dirFilter = d;
  updateCountsAndDirs();
  renderList();
}

function renderList() {
  const kw = document.getElementById('search').value.toLowerCase();
  const listEl = document.getElementById('session-list');
  const filtered = allSessions.filter(s => {
    if (engineFilter !== 'all' && s.engine !== engineFilter) return false;
    if (dirFilter && s.cwd !== dirFilter) return false;
    if (!kw) return true;
    return (s.title + ' ' + s.cwd + ' ' + s.id + ' ' + s.engineLabel).toLowerCase().includes(kw) || s.deepMatched;
  });

  document.getElementById('filter-status').innerText = `匹配 ${filtered.length} 条记录`;
  listEl.innerHTML = filtered.map(s => `
    <div class="s-card ${activeSession && activeSession.id === s.id && activeSession.engine === s.engine ? 'active' : ''}"
         onclick='selectSession(${JSON.stringify(s).replace(/'/g, "&#39;")})'>
      <div class="s-top">
        <span class="tag ${s.engine}">${escapeHtml(s.engineLabel)}</span>
        <span class="s-time">${escapeHtml((s.updatedAt || '').slice(0, 16).replace('T', ' '))}</span>
      </div>
      <div class="s-title">${escapeHtml(s.title)}</div>
      <div class="s-cwd">${escapeHtml(s.cwd || '(未记录工作目录)')}</div>
    </div>
  `).join('') || '<div class="empty-state" style="padding:40px 0;"><p>未找到匹配的会话</p></div>';
}

async function selectSession(s) {
  activeSession = s;
  renderList();
  document.getElementById('detail-header').style.display = 'flex';
  document.getElementById('d-title').innerText = s.title;
  document.getElementById('d-engine').innerText = `[${s.engineLabel}]`;
  document.getElementById('d-id').innerText = `ID: ${s.id}`;
  document.getElementById('d-cwd').innerText = `目录: ${s.cwd || '未记录'}`;

  const stream = document.getElementById('chat-stream');
  stream.innerHTML = '<div class="empty-state"><p>正在加载完整对话记录...</p></div>';
  const res = await fetch('/api/messages?path=' + encodeURIComponent(s.messagesPath));
  const msgs = await res.json();

  stream.innerHTML = msgs.map(m => {
    const isUser = m.role.toLowerCase().includes('user');
    return `
      <div class="msg-box ${isUser ? 'user' : 'assistant'}">
        <div class="msg-head"><span>${escapeHtml(m.role)}</span></div>
        <div class="msg-body">${escapeHtml(m.text)}</div>
      </div>
    `;
  }).join('') || '<div class="empty-state"><p>该会话暂无文本内容</p></div>';
}

async function openTarget(target) {
  if (!activeSession) return;
  const res = await fetch('/api/open', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target, session: activeSession })
  });
  const data = await res.json();
  showToast(data.message);
}

function copySessionInfo() {
  if (!activeSession) return;
  const txt = `Session ID: ${activeSession.id}\n目录: ${activeSession.cwd}\n任务: ${activeSession.title}`;
  navigator.clipboard.writeText(txt);
  showToast('已复制会话 ID 与任务标题到剪贴板');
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
  if (e.key === 'Enter') loadSessions(e.target.value);
});

loadSessions();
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
                matched = []
                for s in sessions:
                    in_meta = deep_q in (s["title"] + s["cwd"] + s["id"] + s["engineLabel"]).lower()
                    in_body = False
                    if not in_meta and s["messagesPath"] and Path(s["messagesPath"]).exists():
                        txt = Path(s["messagesPath"]).read_text(encoding="utf-8", errors="ignore").lower()
                        in_body = deep_q in txt
                    if in_meta or in_body:
                        s["deepMatched"] = in_body
                        matched.append(s)
                sessions = matched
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
                ok, msg = open_in_vscode(s.get("cwd", ""), s.get("id", ""), s.get("title", ""))
            else:
                ok, msg = open_in_cline_cli(s.get("id", ""), s.get("cwd", ""), s.get("engine", "cli"), spawn_new_terminal=True)
            self._send_json({"ok": ok, "message": msg})

def is_port_in_use(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0

def run_web(port=8765, open_browser=True):
    url = f"http://127.0.0.1:{port}"
    if is_port_in_use(port):
        print(f"Cline Hub 已在运行中，正在唤醒浏览器打开 {url} ...")
        if open_browser:
            webbrowser.open(url)
        return

    server = HTTPServer(("127.0.0.1", port), HubRequestHandler)
    print("=" * 56)
    print("  Cline Hub 跨平台会话工作台已启动")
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
    tui_p.add_argument("--no-fzf", action="store_true", help="禁用 fzf，强制使用内置全屏方向键 TUI")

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
