#!/usr/bin/env python3
import argparse
import hmac
import json
import os
import platform
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn


def _configure_stdio():
    """确保在英文 Windows (cp1252) 等非 UTF-8 控制台下输出中文不触发 UnicodeEncodeError"""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_configure_stdio()

# ==========================================
# 0. 全局常量与独立元数据存储（严格隔离原始数据）
# ==========================================

HUB_DIR = Path.home() / ".cline-hub"
HUB_META_PATH = HUB_DIR / "hub_meta.json"
CACHE_TTL_SECONDS = 15.0


class HubMetaStore:
    """独立存储在 ~/.cline-hub/hub_meta.json 的个人元数据（收藏/标签/备注/设置），绝不修改原始会话目录"""

    def __init__(self, path=HUB_META_PATH):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _default_data(self):
        return {"sessions": {}, "settings": {"sshHost": ""}}

    def load(self):
        with self._lock:
            return self._load_unlocked()

    def _load_unlocked(self):
        if not self.path.exists():
            return self._default_data()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8", errors="ignore"))
            if not isinstance(raw, dict):
                return self._default_data()
            if not isinstance(raw.get("sessions"), dict):
                raw["sessions"] = {}
            if not isinstance(raw.get("settings"), dict):
                raw["settings"] = {"sshHost": ""}
            return raw
        except Exception:
            return self._default_data()

    def _save_unlocked(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp_path), str(self.path))

    def update_session_meta(self, session_key, favorite=None, tags=None, note=None):
        with self._lock:
            data = self._load_unlocked()
            entry = data["sessions"].get(session_key, {})
            if favorite is not None:
                entry["favorite"] = bool(favorite)
            if tags is not None:
                if isinstance(tags, str):
                    tags = [t.strip() for t in tags.split(",") if t.strip()]
                elif isinstance(tags, list):
                    tags = [str(t).strip() for t in tags if str(t).strip()]
                else:
                    tags = []
                # 保序去重
                deduped = []
                for t in tags:
                    if t not in deduped:
                        deduped.append(t)
                entry["tags"] = deduped
            if note is not None:
                entry["note"] = str(note)

            # 清理全空条目
            if not entry.get("favorite") and not entry.get("tags") and not entry.get("note", "").strip():
                data["sessions"].pop(session_key, None)
            else:
                data["sessions"][session_key] = entry

            self._save_unlocked(data)
            return data["sessions"].get(session_key, {"favorite": False, "tags": [], "note": ""})

    def update_settings(self, settings_patch):
        with self._lock:
            data = self._load_unlocked()
            if isinstance(settings_patch, dict):
                for k, v in settings_patch.items():
                    if k in ("sshHost",):
                        data["settings"][k] = str(v or "").strip()
            self._save_unlocked(data)
            return data["settings"]


META_STORE = HubMetaStore()


# ==========================================
# 1. 跨平台全量数据聚合引擎（只读，零删除保护）
# ==========================================

def get_cline_data_dirs():
    """扫描用户主目录下归属于单一 cline (cline-sr) 的 .cline / .cline-sr 等配置目录（排除 .cline-hub）"""
    home = Path.home()
    dirs = []
    seen = set()

    candidates = [home / ".cline-sr", home / ".cline"]
    try:
        for p in sorted(home.iterdir()):
            if p.is_dir() and p.name.startswith(".cline") and p.name != ".cline-hub":
                candidates.append(p)
    except Exception:
        pass

    for base in candidates:
        if base.exists() and base.is_dir():
            resolved = str(base.resolve())
            if resolved not in seen:
                seen.add(resolved)
                dirs.append(base)
    return dirs


def get_vscode_tasks_dirs():
    """自动探测 Linux / Windows / macOS 下的 VS Code Cline 插件任务目录（仅 VS Code）"""
    dirs = []
    home = Path.home()
    candidates = [
        home / ".config/Code/User/globalStorage/saoudrizwan.claude-dev",
        home / ".config/Code - Insiders/User/globalStorage/saoudrizwan.claude-dev",
        home / ".vscode-server/data/User/globalStorage/saoudrizwan.claude-dev",
        home / "Library/Application Support/Code/User/globalStorage/saoudrizwan.claude-dev",
        home / "Library/Application Support/Code - Insiders/User/globalStorage/saoudrizwan.claude-dev",
    ]
    if os.name == "nt":
        for env_key in ("APPDATA", "LOCALAPPDATA"):
            base_env = os.environ.get(env_key)
            if base_env:
                base = Path(base_env)
                candidates.extend([
                    base / "Code/User/globalStorage/saoudrizwan.claude-dev",
                    base / "Code - Insiders/User/globalStorage/saoudrizwan.claude-dev",
                ])

    seen = set()
    for p in candidates:
        if p.exists() and p.is_dir():
            rp = str(p.resolve())
            if rp not in seen:
                seen.add(rp)
                dirs.append(p)
    return dirs


def is_allowed_messages_path(path_str, known_paths=None):
    """路径白名单校验：确保只能读取合法的 .cline* 或 VS Code Cline 插件目录下的文件，杜绝任意文件读取"""
    if not path_str:
        return False
    try:
        target = Path(path_str).resolve()
        if not target.is_file():
            return False
        if known_paths and str(target) in known_paths:
            return True
        allowed_roots = get_cline_data_dirs() + get_vscode_tasks_dirs()
        for root in allowed_roots:
            try:
                root_resolved = root.resolve()
                target.relative_to(root_resolved)
                return True
            except ValueError:
                continue
    except Exception:
        return False
    return False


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
        for key in ("text", "thinking", "content", "message", "prompt", "output", "input"):
            if key in node and node[key] is not None:
                val = extract_text_safe(node[key], depth + 1)
                if val.strip():
                    return val
        try:
            return json.dumps(node, ensure_ascii=False)
        except Exception:
            return str(node)
    return str(node)


def strip_user_input_tag(text):
    """解析并清洗 <user_input mode="...">...</user_input> 标签，返回 (clean_text, mode)"""
    if not isinstance(text, str):
        return str(text or ""), ""
    m = re.match(r'^\s*<user_input(?:\s+mode="([^"]*)")?\s*>([\s\S]*?)</user_input>\s*$', text)
    if m:
        return m.group(2).strip(), (m.group(1) or "").strip()
    return text, ""


def _normalize_usage(usage_obj):
    if not isinstance(usage_obj, dict):
        return {
            "inputTokens": 0,
            "outputTokens": 0,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "totalCost": 0.0,
        }
    return {
        "inputTokens": int(usage_obj.get("inputTokens") or usage_obj.get("input_tokens") or 0),
        "outputTokens": int(usage_obj.get("outputTokens") or usage_obj.get("output_tokens") or 0),
        "cacheReadTokens": int(usage_obj.get("cacheReadTokens") or usage_obj.get("cache_read_tokens") or 0),
        "cacheWriteTokens": int(usage_obj.get("cacheWriteTokens") or usage_obj.get("cache_write_tokens") or 0),
        "totalCost": float(usage_obj.get("totalCost") or usage_obj.get("total_cost") or 0.0),
    }


def _is_noise_session(interactive, cwd):
    if interactive is False:
        return True
    cwd_low = str(cwd or "").lower().replace("\\", "/")
    if cwd_low.startswith("/tmp/") or "/temp/" in cwd_low or "cline-autonomy-" in cwd_low:
        return True
    return False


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
            cur.execute(f'PRAGMA table_info("{tbl}")')
            cols = [c[1] for c in cur.fetchall()]
            id_col = next((c for c in cols if c in ("sessionId", "session_id", "id")), None)
            if not id_col:
                continue
            cur.execute(f'SELECT * FROM "{tbl}"')
            for row in cur.fetchall():
                rec = dict(zip(cols, row))
                sid = str(rec.get(id_col, ""))
                if sid:
                    meta_map[sid] = rec
        conn.close()
    except Exception:
        pass
    return meta_map


def parse_cli_history_items(cli_data):
    """将 cline history --json 输出的列表标准化为会话字典列表"""
    items = []
    if not isinstance(cli_data, list):
        return items
    for s in cli_data:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("sessionId") or s.get("session_id") or "").strip()
        if not sid:
            continue
        meta_obj = s.get("metadata") if isinstance(s.get("metadata"), dict) else {}
        usage_raw = meta_obj.get("aggregateUsage") or meta_obj.get("usage") or s.get("usage")
        usage = _normalize_usage(usage_raw)
        if not usage["totalCost"]:
            usage["totalCost"] = float(meta_obj.get("aggregatedAgentsCost") or meta_obj.get("totalCost") or 0.0)

        prompt_clean, _ = strip_user_input_tag(s.get("prompt") or "")
        title = str(meta_obj.get("title") or s.get("title") or "").strip()
        if not title and prompt_clean:
            title = prompt_clean.splitlines()[0][:100]

        cwd = str(s.get("cwd") or s.get("workspaceRoot") or s.get("workspace_root") or "").strip()
        interactive = s.get("interactive")
        if interactive is None:
            interactive = True
        else:
            interactive = bool(interactive)

        items.append({
            "id": sid,
            "key": f"cli:{sid}",
            "engine": "cli",
            "sourceLabel": "Cline CLI",
            "title": title or f"CLI 会话 ({sid})",
            "cwd": cwd,
            "workspaceRoot": str(s.get("workspaceRoot") or cwd),
            "startedAt": str(s.get("startedAt") or ""),
            "endedAt": str(s.get("endedAt") or ""),
            "updatedAt": str(s.get("updatedAt") or s.get("startedAt") or ""),
            "status": str(s.get("status") or "completed"),
            "exitCode": s.get("exitCode"),
            "pid": s.get("pid"),
            "interactive": interactive,
            "provider": str(s.get("provider") or ""),
            "model": str(s.get("model") or ""),
            "teamName": str(s.get("teamName") or ""),
            "isSubagent": bool(s.get("isSubagent", False)),
            "parentSessionId": str(s.get("parentSessionId") or s.get("parent_session_id") or ""),
            "usage": usage,
            "isNoise": _is_noise_session(interactive, cwd),
            "messagesPath": str(s.get("messagesPath") or ""),
        })
    return items


def _merge_cli_session(existing, incoming):
    """按 sessionId 合并来自不同目录扫描与 cline history --json 的同一条会话"""
    if not existing:
        return incoming
    merged = dict(existing)
    for field in (
        "title", "cwd", "workspaceRoot", "startedAt", "endedAt", "updatedAt",
        "status", "provider", "model", "teamName", "parentSessionId", "messagesPath"
    ):
        val = incoming.get(field)
        if val:
            if field == "title" and str(val).startswith("CLI 会话 (") and existing.get("title") and not str(existing["title"]).startswith("CLI 会话 ("):
                continue
            merged[field] = val

    if incoming.get("pid") is not None:
        merged["pid"] = incoming["pid"]
    if incoming.get("exitCode") is not None:
        merged["exitCode"] = incoming["exitCode"]
    if "interactive" in incoming and incoming["interactive"] is False:
        merged["interactive"] = False
    if incoming.get("isSubagent"):
        merged["isSubagent"] = True

    in_usage = incoming.get("usage") or {}
    ex_usage = existing.get("usage") or {}
    if (in_usage.get("inputTokens", 0) + in_usage.get("outputTokens", 0)) >= (ex_usage.get("inputTokens", 0) + ex_usage.get("outputTokens", 0)):
        merged["usage"] = _normalize_usage(in_usage)

    merged["isNoise"] = _is_noise_session(merged.get("interactive", True), merged.get("cwd", ""))
    return merged


def load_all_sessions(limit=0):
    """聚合单一 cline (cline-sr) 与 VS Code 插件的所有历史会话，按 sessionId 统一去重"""
    sessions_by_key = {}
    is_win = os.name == "nt"
    cli_limit = str(limit) if limit > 0 else "999999"

    # 1) 扫描本地 .cline / .cline-sr 等目录（均归属同一个 cline）
    for base_dir in get_cline_data_dirs():
        data_dir = base_dir / "data"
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
                m_obj = {}
                if meta.get("metadata"):
                    try:
                        parsed_m = json.loads(meta["metadata"]) if isinstance(meta["metadata"], str) else meta["metadata"]
                        if isinstance(parsed_m, dict):
                            m_obj = parsed_m
                    except Exception:
                        pass

                title = str(m_obj.get("title") or meta.get("title") or "").strip()
                cwd = str(meta.get("cwd") or meta.get("workspaceRoot") or meta.get("workspace_root") or "").strip()
                interactive = meta.get("interactive")
                if interactive is None:
                    interactive = True
                else:
                    interactive = bool(interactive)

                if not title:
                    try:
                        raw_msgs = json.loads(msg_file.read_text(encoding="utf-8", errors="ignore"))
                        if isinstance(raw_msgs, list):
                            for m in raw_msgs:
                                txt = extract_text_safe(m).strip()
                                txt, _ = strip_user_input_tag(txt)
                                if txt and not txt.startswith("<"):
                                    title = txt.splitlines()[0][:100]
                                    break
                    except Exception:
                        pass

                usage_raw = m_obj.get("aggregateUsage") or m_obj.get("usage")
                key = f"cli:{sid}"
                incoming = {
                    "id": sid,
                    "key": key,
                    "engine": "cli",
                    "sourceLabel": "Cline CLI",
                    "title": title or f"CLI 会话 ({sid})",
                    "cwd": cwd,
                    "workspaceRoot": str(meta.get("workspaceRoot") or meta.get("workspace_root") or cwd),
                    "startedAt": str(meta.get("startedAt") or meta.get("started_at") or ""),
                    "endedAt": str(meta.get("endedAt") or meta.get("ended_at") or ""),
                    "updatedAt": str(meta.get("updatedAt") or meta.get("updated_at") or mtime),
                    "status": str(meta.get("status") or "saved"),
                    "exitCode": meta.get("exitCode") if "exitCode" in meta else meta.get("exit_code"),
                    "pid": meta.get("pid"),
                    "interactive": interactive,
                    "provider": str(meta.get("provider") or ""),
                    "model": str(meta.get("model") or ""),
                    "teamName": str(meta.get("teamName") or meta.get("team_name") or ""),
                    "isSubagent": bool(meta.get("isSubagent") or meta.get("is_subagent") or False),
                    "parentSessionId": str(meta.get("parentSessionId") or meta.get("parent_session_id") or ""),
                    "usage": _normalize_usage(usage_raw),
                    "isNoise": _is_noise_session(interactive, cwd),
                    "messagesPath": str(msg_file),
                }
                sessions_by_key[key] = _merge_cli_session(sessions_by_key.get(key), incoming)

    # 2) 调用唯一 cline 命令补充动态运行时元数据（按 sessionId 统一合并）
    try:
        res = subprocess.run(
            ["cline", "history", "--json", "--limit", cli_limit],
            capture_output=True, text=True, shell=is_win, encoding="utf-8", errors="ignore", timeout=15
        )
        if res.returncode == 0 and res.stdout.strip():
            cli_data = json.loads(res.stdout)
            for incoming in parse_cli_history_items(cli_data):
                key = incoming["key"]
                sessions_by_key[key] = _merge_cli_session(sessions_by_key.get(key), incoming)
    except Exception:
        pass

    # 3) 扫描 VS Code 插件历史（仅 VS Code）
    for storage_root in get_vscode_tasks_dirs():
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

                title = str(idx_meta.get("task") or "").strip()
                cwd = str(idx_meta.get("cwd") or idx_meta.get("workspacePath") or idx_meta.get("cwdOnTaskInitialization") or "").strip()

                if not title:
                    try:
                        raw = json.loads(target_file.read_text(encoding="utf-8", errors="ignore"))
                        if isinstance(raw, list):
                            for item in raw:
                                txt = extract_text_safe(item).strip()
                                txt, _ = strip_user_input_tag(txt)
                                if txt:
                                    title = txt.splitlines()[0][:100]
                                    break
                    except Exception:
                        pass

                usage = _normalize_usage({
                    "inputTokens": idx_meta.get("tokensIn") or 0,
                    "outputTokens": idx_meta.get("tokensOut") or 0,
                    "cacheReadTokens": idx_meta.get("cacheReads") or 0,
                    "cacheWriteTokens": idx_meta.get("cacheWrites") or 0,
                    "totalCost": idx_meta.get("totalCost") or 0.0,
                })

                key = f"vscode:{tid}"
                sessions_by_key[key] = {
                    "id": tid,
                    "key": key,
                    "engine": "vscode",
                    "sourceLabel": "VS Code 插件",
                    "title": title or f"VS Code 任务 ({tid})",
                    "cwd": cwd,
                    "workspaceRoot": cwd,
                    "startedAt": updated_str,
                    "endedAt": "",
                    "updatedAt": updated_str,
                    "status": "extension",
                    "exitCode": None,
                    "pid": None,
                    "interactive": True,
                    "provider": str(idx_meta.get("apiProvider") or ""),
                    "model": str(idx_meta.get("modelId") or ""),
                    "teamName": "",
                    "isSubagent": False,
                    "parentSessionId": "",
                    "usage": usage,
                    "isNoise": False,
                    "messagesPath": str(target_file),
                }

    # 4) 合并独立本地元数据（收藏/标签/备注）
    hub_meta = META_STORE.load().get("sessions", {})
    sessions = []
    for s in sessions_by_key.values():
        m = hub_meta.get(s["key"], {})
        s["favorite"] = bool(m.get("favorite", False))
        s["tags"] = list(m.get("tags", [])) if isinstance(m.get("tags"), list) else []
        s["note"] = str(m.get("note", ""))
        sessions.append(s)

    sessions.sort(key=lambda x: str(x.get("updatedAt", "")), reverse=True)
    if limit > 0:
        return sessions[:limit]
    return sessions


class SessionCache:
    """带 TTL 与线程锁的会话内存缓存，避免高频重复扫盘与子进程阻塞"""

    def __init__(self, ttl=CACHE_TTL_SECONDS):
        self.ttl = ttl
        self._lock = threading.Lock()
        self._sessions = []
        self._known_paths = set()
        self._last_loaded = 0.0

    def get_sessions(self, force_refresh=False):
        now = time.time()
        with self._lock:
            if force_refresh or not self._sessions or (now - self._last_loaded) > self.ttl:
                loaded = load_all_sessions(limit=0)
                self._sessions = loaded
                paths = set()
                for s in loaded:
                    mp = s.get("messagesPath")
                    if mp:
                        try:
                            paths.add(str(Path(mp).resolve()))
                        except Exception:
                            pass
                self._known_paths = paths
                self._last_loaded = time.time()
            else:
                # 即使命中缓存，也同步最新收藏/标签/备注
                hub_meta = META_STORE.load().get("sessions", {})
                for s in self._sessions:
                    m = hub_meta.get(s["key"], {})
                    s["favorite"] = bool(m.get("favorite", False))
                    s["tags"] = list(m.get("tags", [])) if isinstance(m.get("tags"), list) else []
                    s["note"] = str(m.get("note", ""))
            return [dict(s) for s in self._sessions]

    def get_known_paths(self):
        with self._lock:
            return set(self._known_paths)


SESSION_CACHE = SessionCache()


# ==========================================
# 2. 结构化消息解析器（强兼容 Cline / Anthropic / OpenAI）
# ==========================================

_THINKING_RE = re.compile(r"<thinking>([\s\S]*?)</thinking>", re.IGNORECASE)


def _split_text_and_thinking(text):
    """将纯文本中的 <thinking>...</thinking> 拆分为结构化 thinking + text 块"""
    blocks = []
    if not text:
        return blocks
    last_end = 0
    for m in _THINKING_RE.finditer(text):
        before = text[last_end:m.start()].strip()
        if before:
            blocks.append({"type": "text", "text": before})
        thought = m.group(1).strip()
        if thought:
            blocks.append({"type": "thinking", "text": thought})
        last_end = m.end()
    after = text[last_end:].strip()
    if after:
        blocks.append({"type": "text", "text": after})
    return blocks


def parse_structured_messages(raw):
    """将任意原始 JSON 消息列表解析为前端可富文本渲染的结构化消息列表"""
    if isinstance(raw, str):
        return [{"role": "message", "mode": "", "blocks": _split_text_and_thinking(raw)}]
    if isinstance(raw, dict):
        raw = raw.get("messages") or [raw]
    if not isinstance(raw, list):
        return [{"role": "message", "mode": "", "blocks": [{"type": "text", "text": str(raw)}]}]

    result = []
    for m in raw:
        if isinstance(m, str):
            clean, mode = strip_user_input_tag(m)
            blocks = _split_text_and_thinking(clean)
            if blocks:
                result.append({"role": "message", "mode": mode, "blocks": blocks})
            continue

        if not isinstance(m, dict):
            txt = extract_text_safe(m).strip()
            if txt:
                result.append({"role": "message", "mode": "", "blocks": [{"type": "text", "text": txt}]})
            continue

        # VS Code ui_messages.json 兼容处理
        if m.get("type") in ("say", "ask") and "role" not in m:
            subtype = str(m.get("say") or m.get("ask") or "message")
            txt = str(m.get("text") or "").strip()
            if not txt:
                continue
            if subtype == "reasoning":
                result.append({"role": "assistant", "mode": "", "blocks": [{"type": "thinking", "text": txt}]})
            elif subtype in ("tool", "command", "command_output", "browser_action", "use_mcp_server"):
                result.append({
                    "role": "tool",
                    "mode": "",
                    "blocks": [{"type": "tool_use", "name": subtype, "id": "", "input": txt}]
                })
            elif subtype in ("user_feedback", "task"):
                clean, mode = strip_user_input_tag(txt)
                result.append({"role": "user", "mode": mode, "blocks": [{"type": "text", "text": clean}]})
            else:
                result.append({"role": "assistant", "mode": "", "blocks": _split_text_and_thinking(txt)})
            continue

        role = str(m.get("role") or m.get("type") or "message").lower()
        mode = ""
        blocks = []

        # OpenAI role == "tool"
        if role == "tool":
            content_txt = extract_text_safe(m.get("content"))
            blocks.append({
                "type": "tool_result",
                "tool_use_id": str(m.get("tool_call_id") or m.get("id") or ""),
                "name": str(m.get("name") or "tool"),
                "content": content_txt,
                "is_error": bool(m.get("is_error", False)),
            })
            result.append({"role": "tool", "mode": "", "blocks": blocks})
            continue

        # Anthropic / OpenAI / Cline content 处理
        content = m.get("content")
        if isinstance(content, str):
            clean, found_mode = strip_user_input_tag(content)
            if found_mode:
                mode = found_mode
            blocks.extend(_split_text_and_thinking(clean))
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, str):
                    clean, found_mode = strip_user_input_tag(item)
                    if found_mode and not mode:
                        mode = found_mode
                    blocks.extend(_split_text_and_thinking(clean))
                elif isinstance(item, dict):
                    btype = str(item.get("type") or "").lower()
                    if btype in ("thinking", "reasoning"):
                        t_txt = str(item.get("thinking") or item.get("text") or item.get("content") or "").strip()
                        if t_txt:
                            blocks.append({"type": "thinking", "text": t_txt})
                    elif btype in ("tool_use", "tool_call", "function_call"):
                        inp = item.get("input") if "input" in item else item.get("arguments")
                        blocks.append({
                            "type": "tool_use",
                            "name": str(item.get("name") or "tool"),
                            "id": str(item.get("id") or ""),
                            "input": inp if inp is not None else {},
                        })
                    elif btype in ("tool_result", "function_response"):
                        res_txt = extract_text_safe(item.get("content") if "content" in item else item.get("output"))
                        blocks.append({
                            "type": "tool_result",
                            "tool_use_id": str(item.get("tool_use_id") or item.get("id") or ""),
                            "name": str(item.get("name") or "tool_result"),
                            "content": res_txt,
                            "is_error": bool(item.get("is_error", False)),
                        })
                    else:
                        t_txt = extract_text_safe(item)
                        clean, found_mode = strip_user_input_tag(t_txt)
                        if found_mode and not mode:
                            mode = found_mode
                        blocks.extend(_split_text_and_thinking(clean))
        elif content is not None:
            blocks.extend(_split_text_and_thinking(extract_text_safe(content)))

        # OpenAI assistant.tool_calls
        tool_calls = m.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                raw_args = fn.get("arguments", "")
                parsed_args = raw_args
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args)
                    except Exception:
                        parsed_args = raw_args
                blocks.append({
                    "type": "tool_use",
                    "name": str(fn.get("name") or tc.get("name") or "tool"),
                    "id": str(tc.get("id") or ""),
                    "input": parsed_args,
                })

        # OpenAI reasoning_content
        if m.get("reasoning_content"):
            blocks.insert(0, {"type": "thinking", "text": str(m["reasoning_content"])})

        # Fallback: 非标准结构直接提取文本
        if not blocks:
            fallback_txt = extract_text_safe(m).strip()
            clean, found_mode = strip_user_input_tag(fallback_txt)
            if found_mode:
                mode = found_mode
            if clean:
                blocks.append({"type": "text", "text": clean})

        if blocks:
            # 如果 user 消息里全是 tool_result，则把展示角色标为 tool 更清晰
            if role == "user" and all(b.get("type") == "tool_result" for b in blocks):
                role = "tool"
            result.append({"role": role, "mode": mode, "blocks": blocks})

    return result


def load_session_messages(messages_path):
    """读取并结构化解析会话消息"""
    if not messages_path:
        return []
    p = Path(messages_path)
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
        return parse_structured_messages(raw)
    except Exception as e:
        return [{"role": "error", "mode": "", "blocks": [{"type": "text", "text": f"读取消息失败: {e}"}]}]


# ==========================================
# 3. 跨平台动作执行器（单一 Cline CLI / VS Code / Remote-SSH）
# ==========================================

def build_cli_resume_command(session_id, cwd, engine="cli", target_os=None):
    """构建安全的单 cline 恢复命令（不注入多实例环境变量）"""
    sys_name = target_os or platform.system()
    target_dir = cwd if cwd else ""
    if sys_name == "Windows":
        safe_id = str(session_id or "").replace('"', "")
        cli_part = f'cline --id "{safe_id}"' if (engine == "cli" and safe_id) else "cline"
        if target_dir:
            safe_dir = target_dir.replace('"', "")
            return f'cd /d "{safe_dir}" && {cli_part}'
        return cli_part
    else:
        cli_part = f"cline --id {shlex.quote(str(session_id))}" if (engine == "cli" and session_id) else "cline"
        if target_dir:
            return f"cd {shlex.quote(target_dir)} && {cli_part}"
        return cli_part


def build_vscode_remote_uri(cwd, ssh_host):
    """为远程 Linux 场景构建本机浏览器可直接拉起的 VS Code Remote-SSH URI"""
    host = str(ssh_host or "").strip()
    if not host:
        return ""
    path_str = str(cwd or "/").strip()
    if not path_str.startswith("/"):
        path_str = "/" + path_str
    encoded_path = urllib.parse.quote(path_str, safe="/")
    return f"vscode://vscode-remote/ssh-remote+{urllib.parse.quote(host, safe='')}{encoded_path}"


def open_in_vscode(cwd, session_id="", ssh_host=""):
    """打开对应工作目录并唤醒 VS Code Cline 插件；配置了 ssh_host 时返回 Remote-SSH URI"""
    if ssh_host:
        uri = build_vscode_remote_uri(cwd, ssh_host)
        return True, f"已生成 VS Code Remote-SSH 链接 ({ssh_host})", uri

    target_dir = cwd if (cwd and Path(cwd).exists()) else os.getcwd()
    is_win = os.name == "nt"
    editor_cmd = "code"
    cline_uri = "vscode://saoudrizwan.claude-dev"

    try:
        subprocess.Popen([editor_cmd, target_dir], shell=is_win)
        try:
            subprocess.Popen([editor_cmd, "--open-url", cline_uri], shell=is_win)
        except Exception:
            webbrowser.open(cline_uri)
        return True, f"已打开 VS Code 工作区 ({target_dir}) 并唤醒 Cline 插件", ""
    except Exception as e:
        return False, f"启动 VS Code 失败（若在远程 Linux 无桌面环境，请在顶栏配置 SSH Host 使用 Remote-SSH 打开）: {e}", ""


def open_in_cline_cli(session_id, cwd, engine="cli", spawn_new_terminal=False):
    """在单一 Cline CLI 中恢复会话"""
    target_dir = cwd if (cwd and Path(cwd).exists()) else os.getcwd()
    args = ["cline", "--id", str(session_id)] if (engine == "cli" and session_id) else ["cline"]

    if not spawn_new_terminal:
        os.chdir(target_dir)
        subprocess.run(args, shell=(os.name == "nt"))
        return True, "会话已结束"

    sys_name = platform.system()
    resume_cmd = build_cli_resume_command(session_id, target_dir, engine=engine, target_os=sys_name)
    try:
        if sys_name == "Windows":
            subprocess.Popen(f'start cmd /k "{resume_cmd}"', shell=True)
        elif sys_name == "Darwin":
            escaped_inner = resume_cmd.replace("\\", "\\\\").replace('"', '\\"')
            script = f'tell application "Terminal" to do script "{escaped_inner}"'
            subprocess.Popen(["osascript", "-e", script])
        else:
            if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                return False, f"当前为无桌面 Linux 环境，请点击「复制恢复命令」并在终端执行: {resume_cmd}"
            for term in ["gnome-terminal", "konsole", "xfce4-terminal", "alacritty", "kitty", "x-terminal-emulator"]:
                if shutil.which(term):
                    if term == "gnome-terminal":
                        subprocess.Popen(
                            [term, "--working-directory", target_dir, "--", "bash", "-c", f"{resume_cmd}; exec bash"]
                        )
                    else:
                        subprocess.Popen(
                            [term, "-e", "bash", "-c", f"{resume_cmd}; exec bash"]
                        )
                    return True, f"已通过 {term} 启动 Cline CLI"
            return False, f"未检测到图形终端，请点击「复制恢复命令」并在终端执行: {resume_cmd}"
        return True, f"已在新终端窗口启动: {resume_cmd}"
    except Exception as e:
        return False, f"拉起终端失败: {e}"


# ==========================================
# 4. Terminal 模式（Linux 默认入口，保留 fzf 与纯 Python 降级）
# ==========================================

def run_tui(limit=0, use_fzf=True):
    sessions = load_all_sessions(limit=limit)
    # TUI 默认过滤掉非交互测试会话与 subagent，除非全部都是噪音
    clean_sessions = [s for s in sessions if not s.get("isNoise") and not s.get("isSubagent")]
    if clean_sessions:
        sessions = clean_sessions

    if not sessions:
        print("未找到任何 Cline CLI 或 VS Code 插件历史会话。")
        return

    selected = None
    if use_fzf and shutil.which("fzf"):
        lines = []
        for idx, s in enumerate(sessions):
            date_str = str(s["updatedAt"])[:16].replace("T", " ")
            status_tag = f"({s['status']})" if s.get("status") else ""
            model_tag = f"[{s['model']}]" if s.get("model") else ""
            star = "★ " if s.get("favorite") else ""
            tag = f"{star}[{s['sourceLabel']}]{model_tag}{status_tag}"
            clean_title = str(s["title"]).replace("\t", " ").replace("\n", " ")
            lines.append(f"{idx}\t{tag} {date_str}\t{s['cwd']}\t{clean_title}\t{s['id']}")

        fzf_input = "\n".join(lines)
        proc = subprocess.run(
            [
                "fzf", "--delimiter=\t", "--with-nth=2,3,4",
                "--header=Cline Hub 全量检索 (零删除保护) | 输入关键词过滤 | 回车选择打开方式",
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
            if not kw or kw in s["title"].lower() or kw in s["cwd"].lower() or kw in s["id"].lower() or kw in s.get("model", "").lower()
        ]
        for i, s in enumerate(filtered[:80]):
            print(f"[{i}] [{s['sourceLabel']}] {str(s['updatedAt'])[:16]} | {s.get('model') or '-'} | {s['cwd']} | {s['title'][:60]}")
        choice = input("\n输入序号选择会话 (q 退出): ").strip()
        if choice.isdigit() and int(choice) < len(filtered):
            selected = filtered[int(choice)]

    if not selected:
        return

    print("\n" + "=" * 68)
    print(f"已选会话: {selected['title']}")
    print(f"来源: {selected['sourceLabel']} | 状态: {selected['status']} | 模型: {selected.get('model') or '-'}")
    print(f"会话 ID: {selected['id']}")
    print(f"工作目录: {selected['cwd'] or '(未记录目录)'}")
    print(f"恢复命令: {build_cli_resume_command(selected['id'], selected['cwd'], selected['engine'])}")
    print("=" * 68)
    print("请选择打开方式:")
    print("  [1] 使用 Cline CLI 恢复对话")
    print("  [2] 使用 VS Code 打开对应目录并唤醒 Cline 插件")
    print("  [3] 在终端打印完整对话内容")
    print("  [0] 取消")
    act = input("请输入选项 [1/2/3/0]: ").strip()

    if act == "1":
        open_in_cline_cli(selected["id"], selected["cwd"], selected["engine"], spawn_new_terminal=False)
    elif act == "2":
        ok, msg, _ = open_in_vscode(selected["cwd"], selected["id"])
        print(msg)
    elif act == "3":
        for m in load_session_messages(selected["messagesPath"]):
            mode_str = f" [{m['mode']}]" if m.get("mode") else ""
            print(f"\n--- {m['role'].upper()}{mode_str} ---")
            for b in m.get("blocks", []):
                btype = b.get("type")
                if btype == "thinking":
                    print(f"[thinking] {b.get('text', '')[:300]}")
                elif btype == "tool_use":
                    print(f"[tool_use: {b.get('name')}] {b.get('input')}")
                elif btype == "tool_result":
                    print(f"[tool_result: {b.get('name')}] {str(b.get('content', ''))[:500]}")
                else:
                    print(b.get("text", ""))


# ==========================================
# 5. Web Dashboard 模式（100% 离线自包含工作台）
# ==========================================

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Cline Hub - 会话管理台</title>
<style>
  :root {
    --bg: #0b1120;
    --sidebar: #111827;
    --list-bg: #131c2e;
    --panel: #1e293b;
    --panel-alt: #172136;
    --border: #263348;
    --border-light: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #3b82f6;
    --accent-hover: #2563eb;
    --green: #10b981;
    --amber: #f59e0b;
    --purple: #a855f7;
    --red: #ef4444;
    --code-bg: #0d1526;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: system-ui, -apple-system, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg);
    color: var(--text);
    display: flex;
    flex-direction: column;
    height: 100vh;
    overflow: hidden;
  }
  /* 顶栏统计与全局操作 */
  .topbar {
    height: 46px;
    background: #0f172a;
    border-bottom: 1px solid var(--border);
    padding: 0 16px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-shrink: 0;
  }
  .topbar-left { display: flex; align-items: center; gap: 12px; }
  .brand-title { font-size: 15px; font-weight: 700; letter-spacing: 0.3px; display: flex; align-items: center; gap: 8px; }
  .safe-pill { font-size: 11px; color: #34d399; background: rgba(16,185,129,0.12); border: 1px solid rgba(16,185,129,0.3); padding: 2px 8px; border-radius: 999px; font-weight: 600; }
  .stats-strip { display: flex; align-items: center; gap: 14px; font-size: 12px; color: var(--muted); }
  .stat-chip { display: flex; align-items: center; gap: 5px; }
  .stat-chip strong { color: var(--text); font-weight: 600; font-variant-numeric: tabular-nums; }
  .stat-chip.live strong { color: #34d399; }
  .topbar-right { display: flex; align-items: center; gap: 8px; }
  .ssh-input {
    background: var(--bg);
    border: 1px solid var(--border);
    color: var(--text);
    border-radius: 5px;
    padding: 4px 8px;
    font-size: 12px;
    width: 175px;
    outline: none;
  }
  .ssh-input:focus { border-color: var(--accent); }
  .btn-sm {
    padding: 5px 10px;
    border-radius: 5px;
    border: 1px solid var(--border-light);
    background: var(--panel);
    color: var(--text);
    font-size: 12px;
    cursor: pointer;
    transition: 0.15s;
  }
  .btn-sm:hover { background: #293548; }

  /* 主三栏布局 */
  .workspace { flex: 1; display: flex; overflow: hidden; }
  .nav {
    width: 224px;
    background: var(--sidebar);
    border-right: 1px solid var(--border);
    padding: 12px 10px;
    display: flex;
    flex-direction: column;
    gap: 4px;
    overflow-y: auto;
    flex-shrink: 0;
  }
  .nav-section {
    font-size: 11px;
    font-weight: 700;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.6px;
    padding: 10px 10px 4px;
  }
  .nav-item {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 7px 10px;
    border-radius: 6px;
    cursor: pointer;
    font-size: 13px;
    color: var(--muted);
    transition: 0.12s;
  }
  .nav-item:hover { background: rgba(255,255,255,0.05); color: var(--text); }
  .nav-item.active { background: var(--accent); color: #fff; font-weight: 600; }
  .pill { background: rgba(0,0,0,0.28); padding: 1px 7px; border-radius: 10px; font-size: 11px; font-variant-numeric: tabular-nums; }
  .nav-select {
    width: 100%;
    margin-top: 2px;
    padding: 6px 8px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--text);
    font-size: 12px;
    outline: none;
  }
  .nav-toggle {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 6px 10px;
    font-size: 12px;
    color: var(--muted);
    cursor: pointer;
    user-select: none;
    border-radius: 6px;
  }
  .nav-toggle:hover { background: rgba(255,255,255,0.04); color: var(--text); }
  .nav-toggle input { accent-color: var(--accent); cursor: pointer; }

  /* 中栏：会话列表 */
  .list-col {
    width: 400px;
    border-right: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    background: var(--list-bg);
    flex-shrink: 0;
  }
  .search-wrap { padding: 10px 12px; border-bottom: 1px solid var(--border); display: flex; flex-direction: column; gap: 8px; }
  .search-row { display: flex; gap: 6px; }
  .search-box {
    flex: 1;
    padding: 8px 10px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--text);
    font-size: 13px;
    outline: none;
  }
  .search-box:focus { border-color: var(--accent); }
  .list-controls { display: flex; justify-content: space-between; align-items: center; font-size: 11.5px; color: var(--muted); }
  .seg-group { display: flex; background: var(--bg); border: 1px solid var(--border); border-radius: 5px; overflow: hidden; }
  .seg-btn {
    padding: 3px 9px;
    font-size: 11px;
    background: transparent;
    border: none;
    color: var(--muted);
    cursor: pointer;
  }
  .seg-btn.active { background: var(--accent); color: #fff; font-weight: 600; }
  .session-list { flex: 1; overflow-y: auto; }
  .cwd-group-header {
    padding: 7px 14px;
    background: #0f172a;
    border-bottom: 1px solid var(--border);
    font-size: 11.5px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    color: #93c5fd;
    display: flex;
    justify-content: space-between;
    position: sticky;
    top: 0;
    z-index: 2;
  }
  .session-item {
    padding: 12px 14px;
    border-bottom: 1px solid var(--border);
    cursor: pointer;
    transition: background 0.12s;
    border-left: 3px solid transparent;
  }
  .session-item:hover { background: #1a263b; }
  .session-item.active { background: #1e293b; border-left-color: var(--accent); }
  .session-meta { display: flex; justify-content: space-between; align-items: center; gap: 6px; font-size: 11px; color: var(--muted); margin-bottom: 5px; }
  .meta-badges { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
  .badge { padding: 1px 6px; border-radius: 4px; font-weight: 600; font-size: 10.5px; }
  .badge.cli { background: rgba(59,130,246,0.18); color: #93c5fd; border: 1px solid rgba(59,130,246,0.35); }
  .badge.vscode { background: rgba(16,185,129,0.18); color: #6ee7b7; border: 1px solid rgba(16,185,129,0.35); }
  .badge.idle { background: rgba(16,185,129,0.2); color: #34d399; border: 1px solid rgba(16,185,129,0.45); }
  .badge.model { background: rgba(168,85,247,0.16); color: #d8b4fe; border: 1px solid rgba(168,85,247,0.32); }
  .badge.team { background: rgba(245,158,11,0.16); color: #fcd34d; border: 1px solid rgba(245,158,11,0.32); }
  .badge.subagent { background: rgba(148,163,184,0.16); color: #cbd5e1; border: 1px solid rgba(148,163,184,0.3); }
  .badge.noise { background: rgba(239,68,68,0.14); color: #fca5a5; }
  .star-icon { color: #f59e0b; font-size: 12px; }
  .session-title {
    font-size: 13px;
    font-weight: 500;
    line-height: 1.4;
    margin-bottom: 4px;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }
  .session-foot {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    font-size: 11px;
    color: var(--muted);
  }
  .session-cwd { font-family: ui-monospace, monospace; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; flex: 1; }
  .session-tok { font-variant-numeric: tabular-nums; flex-shrink: 0; color: #7dd3fc; }
  .tag-row { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 5px; }
  .user-tag { font-size: 10.5px; padding: 1px 6px; border-radius: 999px; background: rgba(59,130,246,0.16); color: #bfdbfe; }

  /* 右栏：详情与对话 */
  .main { flex: 1; display: flex; flex-direction: column; overflow: hidden; min-width: 0; }
  .toolbar {
    padding: 12px 20px;
    border-bottom: 1px solid var(--border);
    background: var(--sidebar);
    display: flex;
    flex-direction: column;
    gap: 10px;
    flex-shrink: 0;
  }
  .toolbar-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 14px; }
  .toolbar-info { min-width: 0; flex: 1; }
  .toolbar-title-row { display: flex; align-items: center; gap: 8px; margin-bottom: 5px; }
  .toolbar-info h2 { font-size: 15px; line-height: 1.35; word-break: break-word; }
  .fav-btn {
    background: none;
    border: none;
    font-size: 18px;
    cursor: pointer;
    color: var(--muted);
    line-height: 1;
    padding: 2px;
  }
  .fav-btn.active { color: #f59e0b; }
  .detail-pills { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; font-size: 11.5px; color: var(--muted); }
  .detail-cwd { font-family: ui-monospace, monospace; font-size: 11.5px; color: #93c5fd; margin-top: 4px; word-break: break-all; }
  .actions { display: flex; gap: 7px; flex-wrap: wrap; flex-shrink: 0; }
  .btn {
    padding: 6px 11px;
    border-radius: 6px;
    border: none;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    color: #fff;
    transition: 0.15s;
  }
  .btn-cli { background: var(--accent); }
  .btn-cli:hover { background: var(--accent-hover); }
  .btn-vsc { background: var(--green); }
  .btn-vsc:hover { background: #059669; }
  .btn-sec { background: #334155; }
  .btn-sec:hover { background: #475569; }

  /* 备注/标签编辑面板 & Team 关联条 */
  .meta-editor {
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 10px 12px;
    display: none;
    gap: 8px;
    flex-direction: column;
  }
  .meta-editor.open { display: flex; }
  .meta-editor-row { display: flex; gap: 8px; align-items: center; }
  .meta-input {
    flex: 1;
    background: var(--sidebar);
    border: 1px solid var(--border);
    color: var(--text);
    border-radius: 5px;
    padding: 6px 8px;
    font-size: 12px;
    outline: none;
  }
  .meta-input:focus { border-color: var(--accent); }
  .team-bar {
    display: none;
    padding: 7px 20px;
    background: rgba(245,158,11,0.08);
    border-bottom: 1px solid var(--border);
    font-size: 12px;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .team-chip {
    padding: 2px 8px;
    border-radius: 4px;
    background: var(--panel);
    border: 1px solid var(--border-light);
    color: var(--text);
    cursor: pointer;
    font-size: 11.5px;
  }
  .team-chip.current { border-color: var(--amber); color: #fcd34d; }

  /* 对话内容区 */
  .chat-view {
    flex: 1;
    overflow-y: auto;
    padding: 20px 24px 36px;
    display: flex;
    flex-direction: column;
    gap: 14px;
  }
  .msg {
    padding: 14px 18px;
    border-radius: 8px;
    background: var(--panel);
    border: 1px solid var(--border);
    max-width: 980px;
    width: 100%;
  }
  .msg.user { border-left: 3px solid var(--accent); background: #162238; }
  .msg.assistant { border-left: 3px solid var(--green); }
  .msg.tool { border-left: 3px solid var(--amber); background: #181f30; padding: 10px 14px; }
  .msg.error { border-left: 3px solid var(--red); background: #2a161c; }
  .msg-header {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-bottom: 8px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.5px;
    text-transform: uppercase;
  }
  .msg.user .msg-header { color: #60a5fa; }
  .msg.assistant .msg-header { color: #34d399; }
  .msg.tool .msg-header { color: #fbbf24; }
  .mode-pill { font-size: 10px; padding: 1px 6px; border-radius: 4px; background: rgba(59,130,246,0.22); color: #bfdbfe; }

  /* 富文本 Markdown 样式 */
  .md-body { font-size: 13.5px; line-height: 1.65; word-break: break-word; }
  .md-body p { margin-bottom: 8px; }
  .md-body p:last-child { margin-bottom: 0; }
  .md-body h1, .md-body h2, .md-body h3, .md-body h4 { margin: 12px 0 6px; font-weight: 700; color: #f8fafc; }
  .md-body h1 { font-size: 17px; }
  .md-body h2 { font-size: 15.5px; }
  .md-body h3 { font-size: 14px; }
  .md-body ul, .md-body ol { margin: 6px 0 8px 20px; }
  .md-body li { margin-bottom: 3px; }
  .md-body blockquote { border-left: 3px solid var(--border-light); padding-left: 10px; color: var(--muted); margin: 8px 0; }
  .md-body code.inline-code {
    background: rgba(15,23,42,0.85);
    border: 1px solid var(--border);
    padding: 1px 5px;
    border-radius: 4px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 12.5px;
    color: #93c5fd;
  }
  .md-body a { color: #60a5fa; text-decoration: none; }
  .md-body a:hover { text-decoration: underline; }
  .md-body table { border-collapse: collapse; margin: 8px 0; width: 100%; font-size: 12.5px; }
  .md-body th, .md-body td { border: 1px solid var(--border-light); padding: 6px 8px; text-align: left; }
  .md-body th { background: rgba(15,23,42,0.6); }

  /* 代码块与轻量高亮 */
  .code-wrap {
    margin: 8px 0;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--code-bg);
    overflow: hidden;
  }
  .code-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 4px 10px;
    background: #111b30;
    border-bottom: 1px solid var(--border);
    font-size: 11px;
    color: var(--muted);
    font-family: ui-monospace, monospace;
  }
  .copy-code-btn {
    background: #1e293b;
    color: #cbd5e1;
    border: 1px solid var(--border-light);
    border-radius: 4px;
    padding: 2px 7px;
    font-size: 11px;
    cursor: pointer;
  }
  .copy-code-btn:hover { background: #334155; color: #fff; }
  .code-wrap pre {
    padding: 10px 12px;
    overflow-x: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 12.5px;
    line-height: 1.55;
    color: #e2e8f0;
  }
  .hl-kw { color: #c084fc; }
  .hl-str { color: #86efac; }
  .hl-num { color: #fca5a5; }
  .hl-cmt { color: #64748b; font-style: italic; }

  /* 折叠块：Thinking & Tool */
  details.fold-card {
    margin: 6px 0;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: rgba(11,17,32,0.65);
    overflow: hidden;
  }
  details.fold-card.thinking { border-color: rgba(168,85,247,0.35); }
  details.fold-card.tool-use { border-color: rgba(59,130,246,0.35); }
  details.fold-card.tool-result { border-color: rgba(245,158,11,0.32); }
  details.fold-card.tool-error { border-color: rgba(239,68,68,0.5); }
  details.fold-card > summary {
    padding: 7px 11px;
    cursor: pointer;
    font-size: 12px;
    font-weight: 600;
    color: var(--muted);
    display: flex;
    align-items: center;
    gap: 8px;
    user-select: none;
    list-style: none;
  }
  details.fold-card > summary::-webkit-details-marker { display: none; }
  details.fold-card > summary:hover { color: var(--text); background: rgba(255,255,255,0.03); }
  details.fold-card.thinking > summary { color: #d8b4fe; }
  details.fold-card.tool-use > summary { color: #93c5fd; }
  details.fold-card.tool-result > summary { color: #fcd34d; }
  details.fold-card.tool-error > summary { color: #fca5a5; }
  .fold-body {
    padding: 10px 12px;
    border-top: 1px solid var(--border);
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
    line-height: 1.55;
    white-space: pre-wrap;
    word-break: break-word;
    max-height: 460px;
    overflow-y: auto;
    color: #cbd5e1;
  }

  .empty { margin: auto; color: var(--muted); font-size: 13.5px; text-align: center; padding: 30px; }
  .toast {
    position: fixed;
    bottom: 20px;
    right: 20px;
    background: #10b981;
    color: #fff;
    padding: 9px 16px;
    border-radius: 6px;
    display: none;
    font-size: 12.5px;
    box-shadow: 0 6px 18px rgba(0,0,0,0.45);
    z-index: 100;
    max-width: 520px;
    word-break: break-all;
  }
  .toast.err { background: #dc2626; }

  /* Token 鉴权遮罩 */
  .auth-overlay {
    position: fixed;
    inset: 0;
    background: rgba(11,17,32,0.96);
    display: none;
    align-items: center;
    justify-content: center;
    z-index: 200;
  }
  .auth-card {
    background: var(--sidebar);
    border: 1px solid var(--border-light);
    border-radius: 10px;
    padding: 26px 28px;
    width: 360px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .auth-card h3 { font-size: 16px; }
  .auth-card p { font-size: 12.5px; color: var(--muted); }
</style>
</head>
<body>
  <div class="topbar">
    <div class="topbar-left">
      <div class="brand-title"><span>Cline Hub</span><span class="safe-pill">只读 · 零删除保护</span></div>
      <div class="stats-strip" id="stats-strip">
        <span class="stat-chip">会话 <strong id="st-total">0</strong></span>
        <span class="stat-chip live">活跃(idle) <strong id="st-idle">0</strong></span>
        <span class="stat-chip">Input <strong id="st-in">0</strong></span>
        <span class="stat-chip">Output <strong id="st-out">0</strong></span>
        <span class="stat-chip">Cache 命中 <strong id="st-cache">0%</strong></span>
      </div>
    </div>
    <div class="topbar-right">
      <input id="ssh-host" class="ssh-input" placeholder="Remote-SSH Host (可选)" title="远程 Linux 场景填本机 SSH Host 别名，点 VS Code 打开时生成 vscode-remote 链接">
      <button class="btn-sm" onclick="saveSshHost()">保存 Host</button>
      <button class="btn-sm" id="btn-refresh" onclick="fetchSessions('', true)">↻ 刷新</button>
    </div>
  </div>

  <div class="workspace">
    <div class="nav">
      <div class="nav-section">来源</div>
      <div class="nav-item active" data-filter="all" onclick="setSourceFilter('all', this)"><span>全部会话</span><span class="pill" id="cnt-all">0</span></div>
      <div class="nav-item" data-filter="cli" onclick="setSourceFilter('cli', this)"><span>Cline CLI</span><span class="pill" id="cnt-cli">0</span></div>
      <div class="nav-item" data-filter="vscode" onclick="setSourceFilter('vscode', this)"><span>VS Code 插件</span><span class="pill" id="cnt-vsc">0</span></div>
      <div class="nav-item" data-filter="favorite" onclick="setSourceFilter('favorite', this)"><span>★ 我的收藏</span><span class="pill" id="cnt-fav">0</span></div>

      <div class="nav-section">状态</div>
      <div class="nav-item active" data-status="all" onclick="setStatusFilter('all', this)"><span>全部状态</span><span class="pill" id="cnt-st-all">0</span></div>
      <div class="nav-item" data-status="idle" onclick="setStatusFilter('idle', this)"><span>● 活跃 (idle)</span><span class="pill" id="cnt-st-idle">0</span></div>
      <div class="nav-item" data-status="completed" onclick="setStatusFilter('completed', this)"><span>已完成</span><span class="pill" id="cnt-st-done">0</span></div>

      <div class="nav-section">模型筛选</div>
      <select id="model-filter" class="nav-select" onchange="renderList()"><option value="">全部模型</option></select>

      <div class="nav-section">Team 筛选</div>
      <select id="team-filter" class="nav-select" onchange="renderList()"><option value="">全部 Team</option></select>

      <div class="nav-section">视图选项</div>
      <label class="nav-toggle">
        <span>隐藏测试/非交互</span>
        <input type="checkbox" id="toggle-hide-noise" checked onchange="renderList()">
      </label>
      <label class="nav-toggle">
        <span>显示 Subagent</span>
        <input type="checkbox" id="toggle-show-sub" onchange="renderList()">
      </label>
    </div>

    <div class="list-col">
      <div class="search-wrap">
        <div class="search-row">
          <input id="search" class="search-box" placeholder="过滤标题/目录/ID/备注/标签，回车全文搜...">
          <button class="btn-sm" id="btn-clear-deep" style="display:none;" onclick="clearDeepSearch()">清除</button>
        </div>
        <div class="list-controls">
          <span id="list-summary">加载中...</span>
          <div class="seg-group">
            <button class="seg-btn active" id="view-time" onclick="setGroupMode('time')">按时间</button>
            <button class="seg-btn" id="view-cwd" onclick="setGroupMode('cwd')">按目录</button>
          </div>
        </div>
      </div>
      <div id="list" class="session-list"></div>
    </div>

    <div class="main">
      <div id="toolbar" class="toolbar" style="display:none;">
        <div class="toolbar-top">
          <div class="toolbar-info">
            <div class="toolbar-title-row">
              <button id="fav-btn" class="fav-btn" title="收藏/取消收藏" onclick="toggleFavorite()">☆</button>
              <h2 id="detail-title"></h2>
            </div>
            <div class="detail-pills" id="detail-pills"></div>
            <div class="detail-cwd" id="detail-cwd"></div>
          </div>
          <div class="actions">
            <button class="btn btn-cli" onclick="copyResumeCmd()">📋 复制恢复命令</button>
            <button class="btn btn-sec" onclick="copySessionId()">复制 ID</button>
            <button class="btn btn-sec" onclick="launch('cli')">▶ CLI 打开</button>
            <button class="btn btn-vsc" onclick="launch('vscode')">❖ VS Code</button>
            <button class="btn btn-sec" onclick="toggleMetaEditor()">✎ 备注/标签</button>
            <button class="btn btn-sec" id="btn-fold-all" onclick="toggleAllFolds()">展开工具</button>
          </div>
        </div>
        <div id="meta-editor" class="meta-editor">
          <div class="meta-editor-row">
            <input id="edit-tags" class="meta-input" placeholder="自定义标签（逗号分隔，例如: bugfix, prod）">
            <input id="edit-note" class="meta-input" placeholder="个人备注...">
            <button class="btn btn-cli" onclick="saveSessionMeta()">保存</button>
          </div>
        </div>
      </div>
      <div id="team-bar" class="team-bar"></div>
      <div id="chat" class="chat-view"><div class="empty">← 请在左侧选择一个历史会话查看结构化对话与操作选项</div></div>
    </div>
  </div>

  <div id="auth-overlay" class="auth-overlay">
    <div class="auth-card">
      <h3>Cline Hub 访问验证</h3>
      <p>当前服务已启用 --token 鉴权，请输入访问令牌：</p>
      <input id="auth-token-input" type="password" class="search-box" placeholder="输入 Token..." onkeydown="if(event.key==='Enter')submitToken()">
      <button class="btn btn-cli" onclick="submitToken()">确认进入</button>
    </div>
  </div>

  <div id="toast" class="toast"></div>

<script>
let allSessions = [];
let sourceFilter = 'all';
let statusFilter = 'all';
let groupMode = 'time';
let selectedSession = null;
let deepQueryActive = '';
let foldsExpanded = false;
let serverInfo = { os: 'Linux', sshHost: '' };

function fmtNum(n) {
  n = Number(n || 0);
  if (n >= 1000000) return (n / 1000000).toFixed(2) + 'M';
  if (n >= 1000) return (n / 1000).toFixed(1) + 'K';
  return String(n);
}

function escapeHtml(str) {
  return String(str || '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

function showToast(msg, isErr = false) {
  const t = document.getElementById('toast');
  t.innerText = msg;
  t.className = 'toast' + (isErr ? ' err' : '');
  t.style.display = 'block';
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => { t.style.display = 'none'; }, 4200);
}

async function apiFetch(url, opts = {}) {
  const res = await fetch(url, opts);
  if (res.status === 401) {
    document.getElementById('auth-overlay').style.display = 'flex';
    throw new Error('AUTH_REQUIRED');
  }
  return res;
}

async function submitToken() {
  const tok = document.getElementById('auth-token-input').value.trim();
  if (!tok) return;
  const res = await fetch('/api/auth', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token: tok })
  });
  if (res.ok) {
    document.getElementById('auth-overlay').style.display = 'none';
    initApp();
  } else {
    showToast('Token 验证失败', true);
  }
}

async function initApp() {
  try {
    const infoRes = await apiFetch('/api/info');
    serverInfo = await infoRes.json();
    document.getElementById('ssh-host').value = serverInfo.sshHost || '';
    await fetchSessions('', false);
  } catch (e) {
    if (e.message !== 'AUTH_REQUIRED') showToast('初始化失败: ' + e.message, true);
  }
}

async function fetchSessions(deepQuery = '', forceRefresh = false) {
  const btn = document.getElementById('btn-refresh');
  btn.innerText = '加载中...';
  try {
    const qs = new URLSearchParams();
    if (deepQuery) qs.set('q', deepQuery);
    if (forceRefresh) qs.set('refresh', '1');
    const res = await apiFetch('/api/sessions?' + qs.toString());
    allSessions = await res.json();
    deepQueryActive = deepQuery;
    document.getElementById('btn-clear-deep').style.display = deepQuery ? 'inline-block' : 'none';
    populateDynamicFilters();
    renderList();
    if (selectedSession) {
      const updated = allSessions.find(s => s.key === selectedSession.key);
      if (updated) {
        selectedSession = updated;
        renderDetailHeader(updated);
      }
    }
  } catch (e) {
    if (e.message !== 'AUTH_REQUIRED') showToast('加载会话失败: ' + e.message, true);
  } finally {
    btn.innerText = '↻ 刷新';
  }
}

function clearDeepSearch() {
  document.getElementById('search').value = '';
  fetchSessions('', false);
}

function populateDynamicFilters() {
  const modelSel = document.getElementById('model-filter');
  const prevModel = modelSel.value;
  const models = [...new Set(allSessions.map(s => s.model).filter(Boolean))].sort();
  modelSel.innerHTML = '<option value="">全部模型 (' + models.length + ')</option>' +
    models.map(m => `<option value="${escapeHtml(m)}">${escapeHtml(m)}</option>`).join('');
  modelSel.value = models.includes(prevModel) ? prevModel : '';

  const teamSel = document.getElementById('team-filter');
  const prevTeam = teamSel.value;
  const teams = [...new Set(allSessions.map(s => s.teamName).filter(Boolean))].sort();
  teamSel.innerHTML = '<option value="">全部 Team (' + teams.length + ')</option>' +
    teams.map(t => `<option value="${escapeHtml(t)}">${escapeHtml(t)}</option>`).join('');
  teamSel.value = teams.includes(prevTeam) ? prevTeam : '';
}

function setSourceFilter(f, el) {
  document.querySelectorAll('.nav-item[data-filter]').forEach(n => n.classList.remove('active'));
  el.classList.add('active');
  sourceFilter = f;
  renderList();
}

function setStatusFilter(st, el) {
  document.querySelectorAll('.nav-item[data-status]').forEach(n => n.classList.remove('active'));
  el.classList.add('active');
  statusFilter = st;
  renderList();
}

function setGroupMode(mode) {
  groupMode = mode;
  document.getElementById('view-time').classList.toggle('active', mode === 'time');
  document.getElementById('view-cwd').classList.toggle('active', mode === 'cwd');
  renderList();
}

function getFilteredSessions() {
  const hideNoise = document.getElementById('toggle-hide-noise').checked;
  const showSub = document.getElementById('toggle-show-sub').checked;
  const modelVal = document.getElementById('model-filter').value;
  const teamVal = document.getElementById('team-filter').value;
  const kw = document.getElementById('search').value.trim().toLowerCase();

  // 先基于噪音/subagent 计算左侧计数
  const base = allSessions.filter(s => {
    if (hideNoise && s.isNoise) return false;
    if (!showSub && s.isSubagent) return false;
    return true;
  });

  document.getElementById('cnt-all').innerText = base.length;
  document.getElementById('cnt-cli').innerText = base.filter(s => s.engine === 'cli').length;
  document.getElementById('cnt-vsc').innerText = base.filter(s => s.engine === 'vscode').length;
  document.getElementById('cnt-fav').innerText = base.filter(s => s.favorite).length;
  document.getElementById('cnt-st-all').innerText = base.length;
  document.getElementById('cnt-st-idle').innerText = base.filter(s => s.status === 'idle').length;
  document.getElementById('cnt-st-done').innerText = base.filter(s => s.status === 'completed').length;

  const filtered = base.filter(s => {
    if (sourceFilter === 'cli' && s.engine !== 'cli') return false;
    if (sourceFilter === 'vscode' && s.engine !== 'vscode') return false;
    if (sourceFilter === 'favorite' && !s.favorite) return false;
    if (statusFilter !== 'all' && s.status !== statusFilter) return false;
    if (modelVal && s.model !== modelVal) return false;
    if (teamVal && s.teamName !== teamVal) return false;
    if (kw) {
      const hay = [s.title, s.cwd, s.id, s.model, s.teamName, s.note, (s.tags || []).join(' ')].join(' ').toLowerCase();
      if (!hay.includes(kw) && !s.deepMatched) return false;
    }
    return true;
  });

  // 收藏置顶，再按时间倒序
  filtered.sort((a, b) => {
    if (a.favorite !== b.favorite) return a.favorite ? -1 : 1;
    return String(b.updatedAt || '').localeCompare(String(a.updatedAt || ''));
  });
  return filtered;
}

function updateStatsBar(sessions) {
  let idleCnt = 0, inTok = 0, outTok = 0, cacheRead = 0;
  for (const s of sessions) {
    if (s.status === 'idle') idleCnt++;
    const u = s.usage || {};
    inTok += Number(u.inputTokens || 0);
    outTok += Number(u.outputTokens || 0);
    cacheRead += Number(u.cacheReadTokens || 0);
  }
  const hitRate = inTok > 0 ? Math.min(100, Math.round((cacheRead / inTok) * 100)) : 0;
  document.getElementById('st-total').innerText = sessions.length;
  document.getElementById('st-idle').innerText = idleCnt;
  document.getElementById('st-in').innerText = fmtNum(inTok);
  document.getElementById('st-out').innerText = fmtNum(outTok);
  document.getElementById('st-cache').innerText = hitRate + '%';
}

function renderSessionCard(s, idx) {
  const isAct = selectedSession && selectedSession.key === s.key;
  const u = s.usage || {};
  const totalTok = (u.inputTokens || 0) + (u.outputTokens || 0);
  const tagsHtml = (s.tags || []).map(t => `<span class="user-tag">#${escapeHtml(t)}</span>`).join('');
  return `
    <div class="session-item ${isAct ? 'active' : ''}" onclick="selectByIndex(${idx})">
      <div class="session-meta">
        <div class="meta-badges">
          ${s.favorite ? '<span class="star-icon">★</span>' : ''}
          <span class="badge ${s.engine}">${escapeHtml(s.sourceLabel)}</span>
          ${s.status === 'idle' ? '<span class="badge idle">● idle</span>' : ''}
          ${s.model ? `<span class="badge model">${escapeHtml(s.model)}</span>` : ''}
          ${s.teamName ? `<span class="badge team">${escapeHtml(s.teamName)}</span>` : ''}
          ${s.isSubagent ? '<span class="badge subagent">subagent</span>' : ''}
          ${s.isNoise ? '<span class="badge noise">test</span>' : ''}
        </div>
        <span>${escapeHtml((s.updatedAt || '').slice(0, 16).replace('T', ' '))}</span>
      </div>
      <div class="session-title">${escapeHtml(s.title)}</div>
      <div class="session-foot">
        <span class="session-cwd">${escapeHtml(s.cwd || '无工作目录记录')}</span>
        ${totalTok > 0 ? `<span class="session-tok" title="In: ${u.inputTokens} / Out: ${u.outputTokens} / Cache: ${u.cacheReadTokens}">${fmtNum(totalTok)} tok</span>` : ''}
      </div>
      ${(tagsHtml || s.note) ? `<div class="tag-row">${tagsHtml}${s.note ? `<span class="user-tag" style="background:rgba(16,185,129,0.16);color:#6ee7b7;">📝 ${escapeHtml(s.note.slice(0, 36))}</span>` : ''}</div>` : ''}
    </div>
  `;
}

function renderList() {
  const filtered = getFilteredSessions();
  window._currentFiltered = filtered;
  updateStatsBar(filtered);

  const hiddenNoiseCnt = allSessions.filter(s => s.isNoise).length;
  const suffix = deepQueryActive ? ` · 全文搜索 "${deepQueryActive}"` : (hiddenNoiseCnt ? ` · 含 ${hiddenNoiseCnt} 条测试会话` : '');
  document.getElementById('list-summary').innerText = `共 ${filtered.length} 条${suffix}`;

  const listEl = document.getElementById('list');
  if (!filtered.length) {
    listEl.innerHTML = '<div class="empty">未找到匹配的会话记录</div>';
    return;
  }

  if (groupMode === 'time') {
    listEl.innerHTML = filtered.map((s, idx) => renderSessionCard(s, idx)).join('');
  } else {
    const groups = new Map();
    filtered.forEach((s, idx) => {
      const gKey = s.cwd || '(未记录工作目录)';
      if (!groups.has(gKey)) groups.set(gKey, []);
      groups.get(gKey).push({ s, idx });
    });
    let html = '';
    for (const [cwdKey, items] of groups.entries()) {
      html += `<div class="cwd-group-header"><span>📁 ${escapeHtml(cwdKey)}</span><span>${items.length}</span></div>`;
      html += items.map(it => renderSessionCard(it.s, it.idx)).join('');
    }
    listEl.innerHTML = html;
  }
}

function renderDetailHeader(s) {
  document.getElementById('toolbar').style.display = 'flex';
  document.getElementById('detail-title').innerText = s.title;
  const favBtn = document.getElementById('fav-btn');
  favBtn.innerText = s.favorite ? '★' : '☆';
  favBtn.classList.toggle('active', !!s.favorite);

  const u = s.usage || {};
  const pills = [
    `<span class="badge ${s.engine}">${escapeHtml(s.sourceLabel)}</span>`,
    `<span class="badge ${s.status === 'idle' ? 'idle' : 'subagent'}">${escapeHtml(s.status || 'unknown')}${s.pid ? ' · PID ' + s.pid : ''}</span>`,
  ];
  if (s.model) pills.push(`<span class="badge model">${escapeHtml(s.provider ? s.provider + '/' + s.model : s.model)}</span>`);
  if (s.teamName) pills.push(`<span class="badge team">Team: ${escapeHtml(s.teamName)}</span>`);
  if (u.inputTokens || u.outputTokens) {
    pills.push(`<span>Tokens: <strong>${fmtNum(u.inputTokens)}</strong> in / <strong>${fmtNum(u.outputTokens)}</strong> out / <strong>${fmtNum(u.cacheReadTokens)}</strong> cache</span>`);
  }
  pills.push(`<span>ID: <code>${escapeHtml(s.id)}</code></span>`);
  document.getElementById('detail-pills').innerHTML = pills.join('');
  document.getElementById('detail-cwd').innerText = s.cwd ? '📂 ' + s.cwd : '';

  document.getElementById('edit-tags').value = (s.tags || []).join(', ');
  document.getElementById('edit-note').value = s.note || '';

  // Team / Subagent 关联条
  const teamBar = document.getElementById('team-bar');
  if (s.teamName) {
    const siblings = allSessions.filter(x => x.teamName === s.teamName);
    if (siblings.length > 1) {
      teamBar.style.display = 'flex';
      teamBar.innerHTML = `<span style="color:#fcd34d;font-weight:600;">Team 关联 (${siblings.length}):</span>` +
        siblings.map(x => `<span class="team-chip ${x.key === s.key ? 'current' : ''}" onclick="selectByKey('${escapeHtml(x.key)}')">${x.isSubagent ? '[Sub] ' : ''}${escapeHtml(x.title.slice(0, 28))}</span>`).join('');
    } else {
      teamBar.style.display = 'none';
    }
  } else {
    teamBar.style.display = 'none';
  }
}

async function selectByKey(key) {
  const s = allSessions.find(x => x.key === key);
  if (!s) return;
  await selectSessionObj(s);
}

async function selectByIndex(idx) {
  const s = (window._currentFiltered || [])[idx];
  if (!s) return;
  await selectSessionObj(s);
}

async function selectSessionObj(s) {
  selectedSession = s;
  foldsExpanded = false;
  document.getElementById('btn-fold-all').innerText = '展开工具';
  renderList();
  renderDetailHeader(s);

  const chatEl = document.getElementById('chat');
  chatEl.innerHTML = '<div class="empty">正在解析结构化对话内容...</div>';
  try {
    const res = await apiFetch('/api/messages?path=' + encodeURIComponent(s.messagesPath));
    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      chatEl.innerHTML = `<div class="empty">无法读取对话: ${escapeHtml(errData.error || res.statusText)}</div>`;
      return;
    }
    const msgs = await res.json();
    if (!msgs.length) {
      chatEl.innerHTML = '<div class="empty">该会话暂无可展示的对话消息</div>';
      return;
    }
    chatEl.innerHTML = msgs.map(renderMessage).join('');
  } catch (e) {
    if (e.message !== 'AUTH_REQUIRED') {
      chatEl.innerHTML = `<div class="empty">加载对话出错: ${escapeHtml(e.message)}</div>`;
    }
  }
}

// ==========================================
// 100% 离线轻量 Markdown + 代码高亮渲染器
// ==========================================

function highlightCode(code, lang) {
  let html = escapeHtml(code);
  const l = (lang || '').toLowerCase();
  if (!l || l === 'text' || l === 'txt') return html;
  // 简易安全高亮（注释 -> 字符串 -> 关键字 -> 数字）
  const tokens = [];
  const stash = (cls, str) => {
    const id = `\x00TK${tokens.length}\x00`;
    tokens.push(`<span class="${cls}">${str}</span>`);
    return id;
  };
  html = html.replace(/(\/\/[^\n]*|#[^\n]*|\/\*[\s\S]*?\*\/)/g, m => stash('hl-cmt', m));
  html = html.replace(/(&quot;(?:\\.|[^&]|&(?!quot;))*?&quot;|&#39;(?:\\.|[^&]|&(?!#39;))*?&#39;)/g, m => stash('hl-str', m));
  html = html.replace(/\b(def|class|return|import|from|if|elif|else|for|while|try|except|with|as|async|await|const|let|var|function|export|default|true|false|null|None|True|False|func|package|struct|interface|fn|pub|use|SELECT|FROM|WHERE)\b/g, '<span class="hl-kw">$1</span>');
  html = html.replace(/\b(\d+(?:\.\d+)?)\b/g, '<span class="hl-num">$1</span>');
  html = html.replace(/\x00TK(\d+)\x00/g, (_, idx) => tokens[Number(idx)]);
  return html;
}

window._codeStore = [];

function copyCodeById(idx) {
  const raw = window._codeStore[idx] || '';
  navigator.clipboard.writeText(raw).then(() => showToast('已复制代码块'));
}

function renderInlineMd(line) {
  let s = escapeHtml(line);
  s = s.replace(/`([^`]+)`/g, '<code class="inline-code">$1</code>');
  s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/\*([^*]+)\*/g, '<em>$1</em>');
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  return s;
}

function renderMarkdown(md) {
  const src = String(md || '').replace(/\r\n/g, '\n');
  const codeBlocks = [];
  const withPlaceholders = src.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const storeIdx = window._codeStore.length;
    window._codeStore.push(code);
    const id = `\x00CB${codeBlocks.length}\x00`;
    codeBlocks.push(
      `<div class="code-wrap"><div class="code-head"><span>${escapeHtml(lang || 'code')}</span><button class="copy-code-btn" onclick="copyCodeById(${storeIdx})">复制</button></div><pre>${highlightCode(code, lang)}</pre></div>`
    );
    return id;
  });

  const lines = withPlaceholders.split('\n');
  let out = [];
  let inUl = false;
  let inOl = false;
  const closeLists = () => {
    if (inUl) { out.push('</ul>'); inUl = false; }
    if (inOl) { out.push('</ol>'); inOl = false; }
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) {
      closeLists();
      continue;
    }
    if (/^\x00CB\d+\x00$/.test(trimmed)) {
      closeLists();
      out.push(trimmed);
      continue;
    }
    const hm = trimmed.match(/^(#{1,4})\s+(.*)$/);
    if (hm) {
      closeLists();
      const lvl = hm[1].length;
      out.push(`<h${lvl}>${renderInlineMd(hm[2])}</h${lvl}>`);
      continue;
    }
    if (trimmed.startsWith('> ')) {
      closeLists();
      out.push(`<blockquote>${renderInlineMd(trimmed.slice(2))}</blockquote>`);
      continue;
    }
    const ulm = trimmed.match(/^[-*+]\s+(.*)$/);
    if (ulm) {
      if (inOl) { out.push('</ol>'); inOl = false; }
      if (!inUl) { out.push('<ul>'); inUl = true; }
      out.push(`<li>${renderInlineMd(ulm[1])}</li>`);
      continue;
    }
    const olm = trimmed.match(/^\d+\.\s+(.*)$/);
    if (olm) {
      if (inUl) { out.push('</ul>'); inUl = false; }
      if (!inOl) { out.push('<ol>'); inOl = true; }
      out.push(`<li>${renderInlineMd(olm[1])}</li>`);
      continue;
    }
    closeLists();
    out.push(`<p>${renderInlineMd(line)}</p>`);
  }
  closeLists();

  let html = out.join('\n');
  html = html.replace(/\x00CB(\d+)\x00/g, (_, idx) => codeBlocks[Number(idx)]);
  return html;
}

function renderBlock(b) {
  const t = b.type || 'text';
  if (t === 'thinking') {
    const preview = String(b.text || '').replace(/\s+/g, ' ').slice(0, 72);
    return `<details class="fold-card thinking"><summary>💭 思考过程 · <span style="font-weight:400;opacity:0.75;">${escapeHtml(preview)}...</span></summary><div class="fold-body">${escapeHtml(b.text)}</div></details>`;
  }
  if (t === 'tool_use') {
    const body = typeof b.input === 'string' ? b.input : JSON.stringify(b.input || {}, null, 2);
    return `<details class="fold-card tool-use"><summary>🔧 调用工具: ${escapeHtml(b.name || 'tool')}</summary><div class="fold-body">${escapeHtml(body)}</div></details>`;
  }
  if (t === 'tool_result') {
    const cls = b.is_error ? 'tool-error' : 'tool-result';
    const icon = b.is_error ? '❌' : '📦';
    const content = String(b.content || '');
    return `<details class="fold-card ${cls}"><summary>${icon} 工具输出: ${escapeHtml(b.name || 'result')} (${content.length} chars)</summary><div class="fold-body">${escapeHtml(content)}</div></details>`;
  }
  return `<div class="md-body">${renderMarkdown(b.text || '')}</div>`;
}

function renderMessage(m) {
  const role = m.role || 'message';
  const modeHtml = m.mode ? `<span class="mode-pill">${escapeHtml(m.mode)}</span>` : '';
  const blocksHtml = (m.blocks || []).map(renderBlock).join('');
  return `
    <div class="msg ${escapeHtml(role)}">
      <div class="msg-header"><span>${escapeHtml(role)}</span>${modeHtml}</div>
      ${blocksHtml}
    </div>
  `;
}

function toggleAllFolds() {
  foldsExpanded = !foldsExpanded;
  document.querySelectorAll('#chat details.fold-card').forEach(d => { d.open = foldsExpanded; });
  document.getElementById('btn-fold-all').innerText = foldsExpanded ? '折叠工具' : '展开工具';
}

// ==========================================
// 动作与元数据保存
// ==========================================

function copySessionId() {
  if (!selectedSession) return;
  navigator.clipboard.writeText(selectedSession.id);
  showToast('已复制 Session ID: ' + selectedSession.id);
}

async function copyResumeCmd() {
  if (!selectedSession) return;
  const res = await apiFetch('/api/resume-cmd', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session: selectedSession })
  });
  const data = await res.json();
  if (data.command) {
    await navigator.clipboard.writeText(data.command);
    showToast('已复制恢复命令: ' + data.command);
  }
}

async function launch(target) {
  if (!selectedSession) return;
  const sshHost = document.getElementById('ssh-host').value.trim();
  const res = await apiFetch('/api/open', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target, session: selectedSession, sshHost })
  });
  const data = await res.json();
  if (data.uri) {
    window.location.href = data.uri;
  }
  showToast(data.message, !data.ok);
}

function toggleMetaEditor() {
  document.getElementById('meta-editor').classList.toggle('open');
}

async function toggleFavorite() {
  if (!selectedSession) return;
  const nextFav = !selectedSession.favorite;
  const res = await apiFetch('/api/meta', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ key: selectedSession.key, favorite: nextFav })
  });
  if (res.ok) {
    selectedSession.favorite = nextFav;
    const item = allSessions.find(s => s.key === selectedSession.key);
    if (item) item.favorite = nextFav;
    renderDetailHeader(selectedSession);
    renderList();
    showToast(nextFav ? '已加入收藏' : '已取消收藏');
  }
}

async function saveSessionMeta() {
  if (!selectedSession) return;
  const tags = document.getElementById('edit-tags').value;
  const note = document.getElementById('edit-note').value;
  const res = await apiFetch('/api/meta', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ key: selectedSession.key, tags, note })
  });
  if (res.ok) {
    const saved = await res.json();
    selectedSession.tags = saved.tags || [];
    selectedSession.note = saved.note || '';
    const item = allSessions.find(s => s.key === selectedSession.key);
    if (item) { item.tags = selectedSession.tags; item.note = selectedSession.note; }
    renderList();
    document.getElementById('meta-editor').classList.remove('open');
    showToast('已保存备注与标签至 ~/.cline-hub/hub_meta.json');
  }
}

async function saveSshHost() {
  const sshHost = document.getElementById('ssh-host').value.trim();
  const res = await apiFetch('/api/settings', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ sshHost })
  });
  if (res.ok) {
    showToast(sshHost ? `已保存 Remote-SSH Host: ${sshHost}` : '已清除 Remote-SSH Host（将使用本地 VS Code）');
  }
}

document.getElementById('search').addEventListener('input', renderList);
document.getElementById('search').addEventListener('keydown', e => {
  if (e.key === 'Enter') fetchSessions(e.target.value.trim(), false);
});

initApp();
</script>
</body>
</html>
"""


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class HubRequestHandler(BaseHTTPRequestHandler):
    auth_token = ""

    def log_message(self, format, *args):
        pass

    def _send_json(self, data, status=200, extra_headers=None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self, params=None):
        expected = self.auth_token
        if not expected:
            return True

        # 1) Authorization: Bearer <token>
        auth_hdr = self.headers.get("Authorization", "")
        if auth_hdr.startswith("Bearer "):
            candidate = auth_hdr[7:].strip()
            if hmac.compare_digest(candidate, expected):
                return True

        # 2) Query param ?token=...
        if params and "token" in params:
            candidate = params["token"][0]
            if hmac.compare_digest(candidate, expected):
                return True

        # 3) Cookie cline_hub_token=...
        cookie_hdr = self.headers.get("Cookie", "")
        if cookie_hdr:
            c = SimpleCookie()
            try:
                c.load(cookie_hdr)
                if "cline_hub_token" in c and hmac.compare_digest(c["cline_hub_token"].value, expected):
                    return True
            except Exception:
                pass

        self._send_json({"error": "Unauthorized"}, status=401)
        return False

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8", errors="ignore"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/":
            body = DASHBOARD_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if not self._check_auth(params):
            return

        if parsed.path == "/api/info":
            settings = META_STORE.load().get("settings", {})
            self._send_json({
                "os": platform.system(),
                "authEnabled": bool(self.auth_token),
                "sshHost": settings.get("sshHost", ""),
            })
        elif parsed.path == "/api/sessions":
            deep_q = params.get("q", [""])[0].strip().lower()
            force_refresh = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
            sessions = SESSION_CACHE.get_sessions(force_refresh=force_refresh)
            if deep_q:
                matched_sessions = []
                for s in sessions:
                    meta_hay = " ".join([
                        str(s.get("title", "")),
                        str(s.get("cwd", "")),
                        str(s.get("id", "")),
                        str(s.get("model", "")),
                        str(s.get("teamName", "")),
                        str(s.get("note", "")),
                        " ".join(s.get("tags", [])),
                    ]).lower()
                    in_meta = deep_q in meta_hay
                    in_body = False
                    if not in_meta and s.get("messagesPath") and Path(s["messagesPath"]).exists():
                        try:
                            txt = Path(s["messagesPath"]).read_text(encoding="utf-8", errors="ignore").lower()
                            in_body = deep_q in txt
                        except Exception:
                            in_body = False
                    if in_meta or in_body:
                        s["deepMatched"] = in_body
                        matched_sessions.append(s)
                sessions = matched_sessions
            self._send_json(sessions)
        elif parsed.path == "/api/messages":
            mpath = params.get("path", [""])[0]
            if not is_allowed_messages_path(mpath, known_paths=SESSION_CACHE.get_known_paths()):
                self._send_json({"error": "非法或不在白名单内的消息路径"}, status=403)
                return
            self._send_json(load_session_messages(mpath))
        else:
            self._send_json({"error": "Not Found"}, status=404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/api/auth":
            try:
                payload = self._read_json_body()
                tok = str(payload.get("token") or "")
                if not self.auth_token or hmac.compare_digest(tok, self.auth_token):
                    self._send_json(
                        {"ok": True},
                        status=200,
                        extra_headers={"Set-Cookie": f"cline_hub_token={tok}; HttpOnly; SameSite=Lax; Path=/"}
                    )
                else:
                    self._send_json({"ok": False, "error": "Invalid token"}, status=401)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if not self._check_auth(params):
            return

        try:
            payload = self._read_json_body()
        except Exception as e:
            self._send_json({"ok": False, "error": f"无效的 JSON 请求: {e}"}, status=400)
            return

        if parsed.path == "/api/open":
            target = payload.get("target")
            s = payload.get("session", {})
            ssh_host = payload.get("sshHost", "")
            if target == "vscode":
                ok, msg, uri = open_in_vscode(s.get("cwd", ""), s.get("id", ""), ssh_host=ssh_host)
                self._send_json({"ok": ok, "message": msg, "uri": uri})
            else:
                ok, msg = open_in_cline_cli(
                    s.get("id", ""), s.get("cwd", ""), s.get("engine", "cli"),
                    spawn_new_terminal=True
                )
                self._send_json({"ok": ok, "message": msg})
        elif parsed.path == "/api/resume-cmd":
            s = payload.get("session", {})
            cmd = build_cli_resume_command(s.get("id", ""), s.get("cwd", ""), s.get("engine", "cli"))
            self._send_json({"ok": True, "command": cmd})
        elif parsed.path == "/api/meta":
            key = str(payload.get("key") or "").strip()
            if not key:
                self._send_json({"ok": False, "error": "Missing session key"}, status=400)
                return
            saved = META_STORE.update_session_meta(
                key,
                favorite=payload.get("favorite") if "favorite" in payload else None,
                tags=payload.get("tags") if "tags" in payload else None,
                note=payload.get("note") if "note" in payload else None,
            )
            self._send_json(saved)
        elif parsed.path == "/api/settings":
            saved = META_STORE.update_settings(payload)
            self._send_json(saved)
        else:
            self._send_json({"error": "Not Found"}, status=404)


def is_port_in_use(host, port):
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex((probe_host, port)) == 0


def run_web(host="127.0.0.1", port=8765, token="", open_browser=True):
    display_host = "127.0.0.1" if host == "0.0.0.0" else host
    url = f"http://{display_host}:{port}"
    if is_port_in_use(host, port):
        print(f"Cline Hub 已在运行中，正在打开 {url} ...")
        if open_browser:
            webbrowser.open(url)
        return

    HubRequestHandler.auth_token = token or os.environ.get("CLINE_HUB_TOKEN", "")
    server = ThreadedHTTPServer((host, port), HubRequestHandler)
    print("=" * 60)
    print("  Cline Hub Web Dashboard 已启动 (多线程 · 100% 离线)")
    print(f"  监听地址: http://{host}:{port}")
    if host == "0.0.0.0":
        print(f"  本机访问: {url}")
    print(f"  鉴权状态: {'已启用 (--token)' if HubRequestHandler.auth_token else '未启用 (仅建议本机或 SSH 转发使用)'}")
    print("  提示: 保持此窗口开启以维持服务，按 Ctrl+C 退出")
    print("=" * 60)
    if open_browser and host in ("127.0.0.1", "localhost"):
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止服务。")
    finally:
        server.server_close()


# ==========================================
# 6. 双平台差异化默认入口（保持现状）
# ==========================================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Cline Hub - 跨平台会话管理台（Windows 默认 Web，Linux 默认 Terminal UI）"
    )
    sub = parser.add_subparsers(dest="mode", help="显式指定运行模式（可选）")

    tui_p = sub.add_parser("tui", help="启动 Terminal 终端交互模式")
    tui_p.add_argument("--limit", type=int, default=0, help="限制加载条数（默认 0 表示无限制全量加载）")
    tui_p.add_argument("--no-fzf", action="store_true", help="禁用 fzf，强制使用内置纯文本交互菜单")

    web_p = sub.add_parser("web", help="启动 Web Dashboard 可视化管理台")
    web_p.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1，远程访问可设为 0.0.0.0）")
    web_p.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    web_p.add_argument("--token", default="", help="可选访问令牌（也支持环境变量 CLINE_HUB_TOKEN）")
    web_p.add_argument("--no-browser", action="store_true", help="启动时不自动弹出浏览器")

    args = parser.parse_args()

    mode = args.mode
    if not mode:
        mode = "web" if os.name == "nt" else "tui"

    if mode == "web":
        host = getattr(args, "host", "127.0.0.1")
        port = getattr(args, "port", 8765)
        token = getattr(args, "token", "")
        no_browser = getattr(args, "no_browser", False)
        run_web(host=host, port=port, token=token, open_browser=not no_browser)
    else:
        limit = getattr(args, "limit", 0)
        no_fzf = getattr(args, "no_fzf", False)
        run_tui(limit=limit, use_fzf=not no_fzf)
