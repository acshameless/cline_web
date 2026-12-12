#!/usr/bin/env python3
"""
csf (Cline Session Finder) - k9s 风格的跨平台 Cline CLI 会话管理 TUI

核心特性（零第三方依赖，支持 Linux / macOS / Windows 10+ 原生终端）：
- k9s 经典三栏顶部状态头 + 快捷键速查 + 底部面包屑状态栏
- 精确 CJK 中文宽字符对齐的表格视图 + 可切换底部实时预览抽屉
- 经典 `/` 实时过滤 与 `:` 命令栏（:dirs / :here / :idle / :fav / :deep / :summarize / :q）
- `d` 全屏可滚动对话详情视图（Describe）
- `s` 就地调用本机 `cline` CLI LLM 生成真实摘要与标签并独立缓存（~/.cline-session-finder/summaries.json）
- `r` 手动重命名/打标签、`f` 收藏、`c` 复制恢复命令（含 OSC-52 SSH 剪贴板支持）
- `Enter` 退出 TUI 后自动 `cd` 到原工作目录并执行 `cline --id <id>`
- 对 ~/.cline 与 ~/.cline-sr 严格只读（零删除保护）
"""
import argparse
import base64
import json
import os
import platform
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
from datetime import datetime
from pathlib import Path


def _configure_stdio():
    """避免 Windows 非 UTF-8 控制台（如 cp1252）输出中文报错"""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_configure_stdio()

CSF_DIR = Path.home() / ".cline-session-finder"
SUMMARY_CACHE_PATH = CSF_DIR / "summaries.json"
HOOK_LOG_PATH = CSF_DIR / "hook.log"
HOOK_LOCK_DIR = CSF_DIR / "locks"
HOOK_MARKER = "# managed-by: cline-session-finder (csf)"
HOOK_ENV_GUARD = "CSF_IN_HOOK_SUMMARIZE"
SUMMARIZE_TMP_MARKER = "csf-summarize-tmp"

_USER_INPUT_RE = re.compile(r'^\s*<user_input(?:\s+mode="([^"]*)")?\s*>([\s\S]*?)</user_input>\s*$')
_THINKING_RE = re.compile(r"<thinking>[\s\S]*?</thinking>", re.IGNORECASE)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


# ==========================================
# 1. 摘要与收藏缓存（独立存储，绝不碰 .cline*）
# ==========================================

def load_summary_cache(path=SUMMARY_CACHE_PATH):
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_summary_cache(cache, path=SUMMARY_CACHE_PATH):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(p))


# ==========================================
# 2. 单一 cline (cline-sr) 会话全量聚合（只读）
# ==========================================

def get_cline_data_dirs():
    home = Path.home()
    dirs = []
    seen = set()
    candidates = [home / ".cline-sr", home / ".cline"]
    try:
        for p in sorted(home.iterdir()):
            if p.is_dir() and p.name.startswith(".cline") and p.name not in (".cline-hub", ".cline-session-finder"):
                candidates.append(p)
    except Exception:
        pass
    for base in candidates:
        if base.exists() and base.is_dir():
            rp = str(base.resolve())
            if rp not in seen:
                seen.add(rp)
                dirs.append(base)
    return dirs


def strip_user_input_tag(text):
    if not isinstance(text, str):
        return str(text or ""), ""
    m = _USER_INPUT_RE.match(text)
    if m:
        return m.group(2).strip(), (m.group(1) or "").strip()
    return text, ""


def extract_text_safe(node, depth=0):
    if depth > 6 or node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, (int, float, bool)):
        return str(node)
    if isinstance(node, list):
        parts = [extract_text_safe(x, depth + 1) for x in node]
        return "\n".join(p for p in parts if p.strip())
    if isinstance(node, dict):
        btype = str(node.get("type") or "").lower()
        if btype in ("thinking", "reasoning", "tool_use", "tool_call", "tool_result"):
            return ""
        for k in ("text", "content", "message", "prompt"):
            if k in node and node[k] is not None:
                v = extract_text_safe(node[k], depth + 1)
                if v.strip():
                    return v
    return ""


def is_noise_session(interactive, cwd):
    if interactive is False:
        return True
    cwd_low = str(cwd or "").lower().replace("\\", "/")
    if (
        cwd_low.startswith("/tmp/")
        or "/temp/" in cwd_low
        or "cline-autonomy-" in cwd_low
        or SUMMARIZE_TMP_MARKER in cwd_low
    ):
        return True
    return False


def read_sqlite_meta(db_path):
    meta_map = {}
    if not db_path.exists():
        return meta_map
    try:
        uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        for (tbl,) in cur.fetchall():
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


def _merge_session(existing, incoming):
    if not existing:
        return incoming
    merged = dict(existing)
    for field in ("rawTitle", "cwd", "updatedAt", "startedAt", "status", "model", "provider", "teamName", "messagesPath"):
        val = incoming.get(field)
        if val:
            if field == "rawTitle" and str(val).startswith("CLI 会话 (") and existing.get("rawTitle") and not str(existing["rawTitle"]).startswith("CLI 会话 ("):
                continue
            merged[field] = val
    if incoming.get("interactive") is False:
        merged["interactive"] = False
    if incoming.get("isSubagent"):
        merged["isSubagent"] = True
    if incoming.get("mtime", 0) > existing.get("mtime", 0):
        merged["mtime"] = incoming["mtime"]
    merged["isNoise"] = is_noise_session(merged.get("interactive", True), merged.get("cwd", ""))
    return merged


def parse_cli_history_json(cli_data):
    out = []
    if not isinstance(cli_data, list):
        return out
    for s in cli_data:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("sessionId") or s.get("session_id") or "").strip()
        if not sid:
            continue
        meta = s.get("metadata") if isinstance(s.get("metadata"), dict) else {}
        prompt_clean, _ = strip_user_input_tag(s.get("prompt") or "")
        title = str(meta.get("title") or s.get("title") or "").strip()
        if not title and prompt_clean:
            title = prompt_clean.splitlines()[0][:100]
        cwd = str(s.get("cwd") or s.get("workspaceRoot") or s.get("workspace_root") or "").strip()
        interactive = True if s.get("interactive") is None else bool(s.get("interactive"))
        mpath = str(s.get("messagesPath") or "")
        mtime = 0.0
        if mpath and Path(mpath).exists():
            try:
                mtime = Path(mpath).stat().st_mtime
            except Exception:
                pass
        out.append({
            "id": sid,
            "rawTitle": title or f"CLI 会话 ({sid})",
            "cwd": cwd,
            "startedAt": str(s.get("startedAt") or ""),
            "updatedAt": str(s.get("updatedAt") or s.get("startedAt") or ""),
            "status": str(s.get("status") or "completed"),
            "model": str(s.get("model") or ""),
            "provider": str(s.get("provider") or ""),
            "teamName": str(s.get("teamName") or ""),
            "interactive": interactive,
            "isSubagent": bool(s.get("isSubagent", False)),
            "isNoise": is_noise_session(interactive, cwd),
            "messagesPath": mpath,
            "mtime": mtime,
        })
    return out


def load_sessions(include_all=False, cache_path=SUMMARY_CACHE_PATH):
    """聚合所有 CLI 会话并按 sessionId 去重，合并本地摘要与收藏缓存"""
    by_id = {}
    is_win = os.name == "nt"

    for base_dir in get_cline_data_dirs():
        data_dir = base_dir / "data"
        sessions_dir = data_dir / "sessions"
        db_meta = read_sqlite_meta(data_dir / "db" / "sessions.db")
        if not (sessions_dir.exists() and sessions_dir.is_dir()):
            continue
        for folder in sessions_dir.iterdir():
            if not folder.is_dir():
                continue
            sid = folder.name
            msg_file = folder / f"{sid}.messages.json"
            if not msg_file.exists():
                jfiles = list(folder.glob("*.json"))
                msg_file = jfiles[0] if jfiles else None
            if not msg_file or not msg_file.exists():
                continue

            st_mtime = msg_file.stat().st_mtime
            mtime_iso = datetime.fromtimestamp(st_mtime).isoformat()
            meta = db_meta.get(sid, {})
            m_obj = {}
            if meta.get("metadata"):
                try:
                    parsed_m = json.loads(meta["metadata"]) if isinstance(meta["metadata"], str) else meta["metadata"]
                    if isinstance(parsed_m, dict):
                        m_obj = parsed_m
                except Exception:
                    pass
            cwd = str(meta.get("cwd") or meta.get("workspaceRoot") or meta.get("workspace_root") or "").strip()
            title = str(m_obj.get("title") or meta.get("title") or "").strip()
            interactive = True if meta.get("interactive") is None else bool(meta.get("interactive"))
            inc = {
                "id": sid,
                "rawTitle": title or f"CLI 会话 ({sid})",
                "cwd": cwd,
                "startedAt": str(meta.get("startedAt") or meta.get("started_at") or ""),
                "updatedAt": str(meta.get("updatedAt") or meta.get("updated_at") or mtime_iso),
                "status": str(meta.get("status") or "saved"),
                "model": str(meta.get("model") or ""),
                "provider": str(meta.get("provider") or ""),
                "teamName": str(meta.get("teamName") or meta.get("team_name") or ""),
                "interactive": interactive,
                "isSubagent": bool(meta.get("isSubagent") or meta.get("is_subagent") or False),
                "isNoise": is_noise_session(interactive, cwd),
                "messagesPath": str(msg_file),
                "mtime": st_mtime,
            }
            by_id[sid] = _merge_session(by_id.get(sid), inc)

    try:
        res = subprocess.run(
            ["cline", "history", "--json", "--limit", "999999"],
            capture_output=True, text=True, shell=is_win, encoding="utf-8", errors="ignore", timeout=15
        )
        if res.returncode == 0 and res.stdout.strip():
            for inc in parse_cli_history_json(json.loads(res.stdout)):
                sid = inc["id"]
                by_id[sid] = _merge_session(by_id.get(sid), inc)
    except Exception:
        pass

    cache = load_summary_cache(cache_path)
    sessions = []
    for s in by_id.values():
        if not include_all and (s.get("isNoise") or s.get("isSubagent")):
            continue
        c = cache.get(s["id"], {})
        s["summary"] = str(c.get("summary") or "").strip()
        s["tags"] = list(c.get("tags") or []) if isinstance(c.get("tags"), list) else []
        s["touchedFiles"] = list(c.get("touched_files") or []) if isinstance(c.get("touched_files"), list) else []
        s["summarySource"] = str(c.get("source") or "")
        s["summaryMtime"] = float(c.get("mtime") or 0.0)
        s["favorite"] = bool(c.get("favorite", False))
        sessions.append(s)

    sessions.sort(key=lambda x: (1 if x.get("favorite") else 0, str(x.get("updatedAt", ""))), reverse=True)
    return sessions


# ==========================================
# 3. 对话精华提取与 LLM 摘要生成
# ==========================================

def extract_session_digest(messages_path, max_user_turns=4, max_chars=2400):
    info = {
        "userTurns": [],
        "lastAssistant": "",
        "touchedFiles": [],
        "toolsUsed": [],
        "turnCount": 0,
        "conversation": [],
        "digestText": "",
    }
    if not messages_path or not Path(messages_path).exists():
        return info

    try:
        raw = json.loads(Path(messages_path).read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return info

    if isinstance(raw, dict):
        raw = raw.get("messages") or [raw]
    if not isinstance(raw, list):
        return info

    files_seen = []
    tools_seen = []

    def add_file(val):
        if not val or not isinstance(val, str):
            return
        name = val.strip().replace("\\", "/")
        if len(name) > 120 or "\n" in name:
            return
        short = "/".join(name.split("/")[-2:]) if "/" in name else name
        if short and short not in files_seen:
            files_seen.append(short)

    def add_tool(name):
        if name and name not in tools_seen:
            tools_seen.append(name)

    all_user = []
    last_asst = ""

    for m in raw:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or m.get("type") or "").lower()
        content = m.get("content")
        turn_tools = []

        if isinstance(content, list):
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = str(blk.get("type") or "").lower()
                if btype in ("tool_use", "tool_call", "function_call"):
                    tname = str(blk.get("name") or "")
                    add_tool(tname)
                    turn_tools.append(tname)
                    inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                    for fk in ("path", "file_path", "filePath", "target_file", "filename"):
                        if fk in inp:
                            add_file(inp[fk])
        if isinstance(m.get("tool_calls"), list):
            for tc in m["tool_calls"]:
                if isinstance(tc, dict):
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    tname = str(fn.get("name") or "")
                    add_tool(tname)
                    turn_tools.append(tname)
                    try:
                        args = json.loads(fn.get("arguments") or "{}") if isinstance(fn.get("arguments"), str) else {}
                        for fk in ("path", "file_path", "filePath", "filename"):
                            if fk in args:
                                add_file(args[fk])
                    except Exception:
                        pass

        txt = extract_text_safe(content).strip()
        txt = _THINKING_RE.sub("", txt).strip()
        txt, mode = strip_user_input_tag(txt)
        if not txt and not turn_tools:
            continue

        if role == "user":
            info["turnCount"] += 1
            if txt:
                all_user.append(txt[:400])
                info["conversation"].append(("USER" + (f" [{mode}]" if mode else ""), txt[:1200]))
        elif role == "assistant":
            if txt:
                last_asst = txt[:500]
            label = "ASSISTANT" + (f" (tools: {', '.join(turn_tools[:4])})" if turn_tools else "")
            info["conversation"].append((label, txt[:1200] if txt else f"[调用工具: {', '.join(turn_tools)}]"))

    if len(all_user) <= max_user_turns:
        selected_users = all_user
    else:
        selected_users = all_user[:2] + all_user[-(max_user_turns - 2):]

    info["userTurns"] = selected_users
    info["lastAssistant"] = last_asst
    info["touchedFiles"] = files_seen[:12]
    info["toolsUsed"] = tools_seen[:10]

    parts = []
    if info["touchedFiles"]:
        parts.append("涉及文件: " + ", ".join(info["touchedFiles"]))
    if info["toolsUsed"]:
        parts.append("使用工具: " + ", ".join(info["toolsUsed"]))
    for idx, ut in enumerate(selected_users, 1):
        parts.append(f"用户消息{idx}: {ut}")
    if last_asst:
        parts.append(f"助手最终回复: {last_asst}")
    info["digestText"] = "\n".join(parts)[:max_chars]
    return info


def build_heuristic_summary(session, digest=None):
    if digest is None:
        digest = extract_session_digest(session.get("messagesPath", ""))
    turns = digest.get("userTurns") or []
    files = digest.get("touchedFiles") or []
    meaningful = [t.splitlines()[0].strip() for t in turns if len(t.strip()) >= 8]
    base = meaningful[-1] if meaningful else (turns[-1].splitlines()[0].strip() if turns else session.get("rawTitle", ""))
    base = re.sub(r"\s+", " ", base)[:68]
    if files:
        file_hint = ", ".join(files[:2])
        if file_hint not in base:
            return f"{base} [{file_hint}]"
    return base or session.get("rawTitle", "")


def _parse_llm_json_response(raw_output):
    text_candidates = []
    for line in raw_output.splitlines():
        line_s = line.strip()
        if not line_s:
            continue
        try:
            obj = json.loads(line_s)
            if isinstance(obj, dict):
                if "summary" in obj:
                    return obj
                for k in ("text", "result", "content", "message"):
                    if isinstance(obj.get(k), str) and obj[k].strip():
                        text_candidates.append(obj[k])
        except Exception:
            pass
    text_candidates.append(raw_output)

    for blob in reversed(text_candidates):
        for m in reversed(list(re.finditer(r"\{[\s\S]*?\}", blob))):
            try:
                parsed = json.loads(m.group(0))
                if isinstance(parsed, dict) and parsed.get("summary"):
                    return parsed
            except Exception:
                continue
    return None


def summarize_with_cline_cli(session, digest, model="", cline_cmd="", timeout=90):
    prompt = (
        "请根据下面这段 Cline 历史会话记录，提炼该会话**真正完成或讨论的核心任务**（不要被第一句闲聊或误导性标题干扰）。\n"
        "严格要求：\n"
        "1. 不要调用任何工具，不要读取或修改任何文件。\n"
        "2. 只输出一行合法 JSON，格式为：{\"summary\": \"15到32字以内的中文精准任务总结\", \"tags\": [\"关键词1\", \"关键词2\", \"关键词3\"]}\n\n"
        f"工作目录: {session.get('cwd') or '(未知)'}\n"
        f"原标题: {session.get('rawTitle') or '(无)'}\n"
        f"会话精华:\n{digest.get('digestText') or '(无正文)'}\n"
    )

    tmp_cwd = Path(tempfile.gettempdir()) / SUMMARIZE_TMP_MARKER
    tmp_cwd.mkdir(parents=True, exist_ok=True)
    is_win = os.name == "nt"

    if cline_cmd:
        cmd = shlex.split(cline_cmd) + [prompt]
    else:
        cmd = ["cline", "--json"]
        if model:
            cmd.extend(["-m", model])
        cmd.append(prompt)

    try:
        sub_env = os.environ.copy()
        sub_env[HOOK_ENV_GUARD] = "1"
        res = subprocess.run(
            cmd,
            cwd=str(tmp_cwd),
            env=sub_env,
            capture_output=True,
            text=True,
            shell=is_win,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout,
        )
        combined = (res.stdout or "") + "\n" + (res.stderr or "")
        parsed = _parse_llm_json_response(combined)
        if parsed and parsed.get("summary"):
            tags = parsed.get("tags") if isinstance(parsed.get("tags"), list) else []
            return {
                "summary": str(parsed["summary"]).strip()[:100],
                "tags": [str(t).strip() for t in tags if str(t).strip()][:5],
                "source": "cline-llm",
            }
        return None
    except Exception:
        return None


def summarize_one_session(session, cache_path=SUMMARY_CACHE_PATH, model="", cline_cmd="", heuristic_only=False, preserve_manual=False):
    """总结单条会话并写入本地缓存，返回 (summary, tags, source)"""
    cache = load_summary_cache(cache_path)
    prev = cache.get(session["id"], {})
    if preserve_manual and prev.get("source") == "manual" and prev.get("summary"):
        return prev["summary"], list(prev.get("tags") or []), "manual"

    digest = extract_session_digest(session.get("messagesPath", ""))
    result = None
    if not heuristic_only:
        result = summarize_with_cline_cli(
            session, digest, model=model, cline_cmd=cline_cmd or os.environ.get("CSF_CLINE_CMD", "")
        )
    if result:
        summary = result["summary"]
        tags = result["tags"]
        source = result["source"]
    else:
        summary = build_heuristic_summary(session, digest)
        tags = digest.get("touchedFiles", [])[:3]
        source = "heuristic"

    cache = load_summary_cache(cache_path)
    prev = cache.get(session["id"], {})
    if preserve_manual and prev.get("source") == "manual" and prev.get("summary"):
        return prev["summary"], list(prev.get("tags") or []), "manual"
    cache[session["id"]] = {
        "mtime": session.get("mtime", 0.0),
        "summary": summary,
        "tags": tags,
        "touched_files": digest.get("touchedFiles", []),
        "cwd": session.get("cwd", ""),
        "source": source,
        "favorite": bool(prev.get("favorite", session.get("favorite", False))),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    save_summary_cache(cache, cache_path)
    session["summary"] = summary
    session["tags"] = tags
    session["touchedFiles"] = digest.get("touchedFiles", [])
    session["summarySource"] = source
    session["summaryMtime"] = session.get("mtime", 0.0)
    return summary, tags, source


# ==========================================
# 4. 路径辅助、剪贴板与会话过滤
# ==========================================

def shorten_path(p):
    if not p:
        return "(无目录)"
    home = str(Path.home())
    if p.startswith(home):
        return "~" + p[len(home):]
    return p


def _norm_path(p):
    if not p:
        return ""
    try:
        return os.path.normcase(os.path.normpath(os.path.abspath(p)))
    except Exception:
        return str(p).lower().replace("\\", "/")


def _is_under_cwd(session_cwd, current_cwd):
    if not session_cwd:
        return False
    sc = _norm_path(session_cwd)
    cc = _norm_path(current_cwd)
    return sc == cc or sc.startswith(cc + os.sep)


def build_resume_command(session_id, cwd, target_os=None):
    sys_name = target_os or platform.system()
    if sys_name == "Windows":
        safe_id = str(session_id).replace('"', "")
        if cwd:
            safe_dir = str(cwd).replace('"', "")
            return f'cd /d "{safe_dir}" && cline --id "{safe_id}"'
        return f'cline --id "{safe_id}"'
    else:
        cli_part = f"cline --id {shlex.quote(str(session_id))}"
        if cwd:
            return f"cd {shlex.quote(str(cwd))} && {cli_part}"
        return cli_part


def copy_to_clipboard(text):
    """跨平台复制到剪贴板（支持 macOS/Windows/Linux 以及 SSH 下的 OSC-52 转义序列）"""
    sys_name = platform.system()
    try:
        if sys_name == "Darwin" and shutil.which("pbcopy"):
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
            return True
        if sys_name == "Windows":
            subprocess.run(["clip"], input=text.encode("utf-16le"), check=True)
            return True
        for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
            if shutil.which(cmd[0]):
                subprocess.run(cmd, input=text.encode("utf-8"), check=True)
                return True
    except Exception:
        pass
    # 降级：发送 OSC-52 终端剪贴板序列（支持大多数现代终端 & SSH）
    try:
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        sys.stdout.write(f"\x1b]52;c;{b64}\x07")
        sys.stdout.flush()
        return True
    except Exception:
        return False


def display_title(s):
    if s.get("summary"):
        tag_str = (" #" + " #".join(s["tags"][:3])) if s.get("tags") else ""
        return f"{s['summary']}{tag_str}"
    return f"[待总结] {s.get('rawTitle', '')}"


def filter_sessions(sessions, keyword="", here=False, cwd_filter="", deep=False, idle_only=False, fav_only=False):
    cur_dir = os.getcwd()
    kw = (keyword or "").strip().lower()
    out = []
    for s in sessions:
        if here and not _is_under_cwd(s.get("cwd", ""), cur_dir):
            continue
        if cwd_filter and _norm_path(s.get("cwd", "")) != _norm_path(cwd_filter):
            continue
        if idle_only and s.get("status") != "idle":
            continue
        if fav_only and not s.get("favorite"):
            continue
        if kw:
            hay = " ".join([
                s.get("summary", ""),
                " ".join(s.get("tags", [])),
                " ".join(s.get("touchedFiles", [])),
                s.get("cwd", ""),
                s.get("rawTitle", ""),
                s.get("id", ""),
                s.get("model", ""),
                s.get("teamName", ""),
            ]).lower()
            matched = kw in hay
            if not matched and deep and s.get("messagesPath") and Path(s["messagesPath"]).exists():
                try:
                    body = Path(s["messagesPath"]).read_text(encoding="utf-8", errors="ignore").lower()
                    matched = kw in body
                except Exception:
                    matched = False
            if not matched:
                continue
        out.append(s)
    return out


def resume_session(session, print_only=False):
    cwd = session.get("cwd", "")
    cmd_str = build_resume_command(session["id"], cwd)
    if print_only:
        print(cmd_str)
        return
    print(f"\n>>> 工作目录: {cwd or os.getcwd()}")
    print(f">>> 执行命令: {cmd_str}\n")
    if cwd and Path(cwd).exists():
        os.chdir(cwd)
    elif cwd:
        print(f"[警告] 原目录不存在: {cwd}，将在当前目录恢复。")
    subprocess.run(["cline", "--id", session["id"]], shell=(os.name == "nt"))


# ==========================================
# 5. k9s 风格零依赖跨平台 TUI 引擎
# ==========================================

# k9s 经典 256 色调色板
RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
FG_CYAN = "\x1b[38;5;51m"       # k9s 标志性边框/键位青色
FG_BLUE = "\x1b[38;5;75m"       # 目录/路径蓝
FG_GREEN = "\x1b[38;5;48m"      # idle / 活跃绿
FG_YELLOW = "\x1b[38;5;220m"    # 收藏 / 标题 / 提示金黄
FG_ORANGE = "\x1b[38;5;208m"    # 命令栏 / 警告橙
FG_MAGENTA = "\x1b[38;5;177m"   # 模型紫
FG_GRAY = "\x1b[38;5;244m"      # 辅助灰
FG_WHITE = "\x1b[38;5;255m"     # 正文白
FG_BORDER = "\x1b[38;5;38m"     # k9s 面板边框青蓝
BG_SEL = "\x1b[48;5;24m\x1b[38;5;231m"   # k9s 选中高亮条（深青底白字）
BG_CRUMB = "\x1b[48;5;31m\x1b[38;5;231m" # 底部面包屑胶囊
BG_BAR = "\x1b[48;5;235m"


def char_width(ch):
    """计算单个字符在终端中占用的显示列宽（精准支持中文双宽字符）"""
    if not ch:
        return 0
    o = ord(ch)
    if o < 32 or o == 127:
        return 0
    if unicodedata.combining(ch):
        return 0
    ea = unicodedata.east_asian_width(ch)
    return 2 if ea in ("W", "F") else 1


def display_width(text):
    """计算不含 ANSI 转义序列的字符串显示列宽"""
    plain = _ANSI_RE.sub("", str(text or ""))
    return sum(char_width(c) for c in plain)


def truncate_display(text, max_width, suffix="…"):
    """按终端显示列宽安全截断纯文本，避免破坏右侧边框"""
    s = str(text or "").replace("\r", "").replace("\n", " ").replace("\t", " ")
    if max_width <= 0:
        return ""
    if display_width(s) <= max_width:
        return s
    suf_w = display_width(suffix)
    limit = max(0, max_width - suf_w)
    out = []
    w = 0
    for ch in s:
        cw = char_width(ch)
        if w + cw > limit:
            break
        out.append(ch)
        w += cw
    return "".join(out) + (suffix if max_width >= suf_w else "")


def pad_display(text, width):
    """按显示列宽左对齐填充空格（支持含 ANSI 颜色码的字符串）"""
    dw = display_width(text)
    if dw >= width:
        return text
    return text + (" " * (width - dw))


def clip_ansi(text, max_width):
    """按显示列宽裁剪含 ANSI 颜色码的字符串，绝不超宽且自动补齐 RESET"""
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    out = []
    w = 0
    i = 0
    s = str(text)
    n = len(s)
    has_ansi = False
    while i < n:
        m = _ANSI_RE.match(s, i)
        if m:
            out.append(m.group(0))
            has_ansi = True
            i = m.end()
            continue
        ch = s[i]
        cw = char_width(ch)
        if w + cw > max_width:
            break
        out.append(ch)
        w += cw
        i += 1
    if has_ansi:
        out.append(RESET)
    return "".join(out)


def fit_ansi(text, width):
    """先裁剪再填充，严格保证输出显示宽度 == width"""
    return pad_display(clip_ansi(text, width), width)


def wrap_display(text, width):
    """按显示列宽自动换行，供详情/预览面板使用"""
    if width <= 4:
        return [str(text or "")]
    lines = []
    for raw_line in str(text or "").replace("\r", "").split("\n"):
        if not raw_line:
            lines.append("")
            continue
        cur = []
        w = 0
        for ch in raw_line:
            cw = char_width(ch)
            if w + cw > width and cur:
                lines.append("".join(cur))
                cur = [ch]
                w = cw
            else:
                cur.append(ch)
                w += cw
        if cur:
            lines.append("".join(cur))
    return lines


class RawTerminal:
    """跨平台原生终端控制器（Linux/macOS termios + Windows msvcrt/VT100）"""

    def __init__(self):
        self._is_win = (os.name == "nt")
        self._orig_termios = None
        self._fd = None
        self.resized = False

    def __enter__(self):
        if self._is_win:
            try:
                import ctypes
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
                mode = ctypes.c_uint32()
                if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                    kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            except Exception:
                pass
        else:
            import termios
            import tty
            self._fd = sys.stdin.fileno()
            self._orig_termios = termios.tcgetattr(self._fd)
            tty.setraw(self._fd)
            try:
                signal.signal(signal.SIGWINCH, self._on_resize)
            except Exception:
                pass
        # 进入备用屏幕缓冲区 + 隐藏光标
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J\x1b[H")
        sys.stdout.flush()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        sys.stdout.write("\x1b[0m\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        if not self._is_win and self._orig_termios is not None and self._fd is not None:
            import termios
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._orig_termios)

    def _on_resize(self, signum, frame):
        self.resized = True

    def get_size(self):
        sz = shutil.get_terminal_size((120, 32))
        return max(60, sz.columns), max(16, sz.lines)

    def read_key(self, timeout=0.15):
        """读取单个按键，返回标准化键名（UP/DOWN/ENTER/ESC/BACKSPACE/PGUP/PGDN/TAB/CTRL_C/字符）"""
        if self._is_win:
            import msvcrt
            import time
            deadline = time.time() + timeout
            while time.time() < deadline:
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("\x00", "\xe0"):
                        code = msvcrt.getwch()
                        return {"H": "UP", "P": "DOWN", "K": "LEFT", "M": "RIGHT", "I": "PGUP", "Q": "PGDN", "G": "HOME", "O": "END"}.get(code, "")
                    if ch == "\r":
                        return "ENTER"
                    if ch == "\x1b":
                        return "ESC"
                    if ch == "\x08":
                        return "BACKSPACE"
                    if ch == "\t":
                        return "TAB"
                    if ch == "\x03":
                        return "CTRL_C"
                    if ch == "\x04":
                        return "CTRL_D"
                    if ch == "\x15":
                        return "CTRL_U"
                    return ch
                time.sleep(0.015)
            return None
        else:
            import select
            r, _, _ = select.select([sys.stdin], [], [], timeout)
            if not r:
                return None
            b1 = os.read(self._fd, 1)
            if not b1:
                return None
            if b1 == b"\x03":
                return "CTRL_C"
            if b1 == b"\x04":
                return "CTRL_D"
            if b1 == b"\x15":
                return "CTRL_U"
            if b1 in (b"\r", b"\n"):
                return "ENTER"
            if b1 == b"\t":
                return "TAB"
            if b1 in (b"\x7f", b"\x08"):
                return "BACKSPACE"
            if b1 == b"\x1b":
                # 检查是否为方向键/翻页转义序列
                r2, _, _ = select.select([sys.stdin], [], [], 0.03)
                if not r2:
                    return "ESC"
                b2 = os.read(self._fd, 1)
                if b2 == b"[":
                    r3, _, _ = select.select([sys.stdin], [], [], 0.03)
                    if not r3:
                        return "ESC"
                    b3 = os.read(self._fd, 1)
                    if b3 == b"A":
                        return "UP"
                    if b3 == b"B":
                        return "DOWN"
                    if b3 == b"C":
                        return "RIGHT"
                    if b3 == b"D":
                        return "LEFT"
                    if b3 == b"H":
                        return "HOME"
                    if b3 == b"F":
                        return "END"
                    if b3 in (b"5", b"6"):
                        select.select([sys.stdin], [], [], 0.02)
                        os.read(self._fd, 1)
                        return "PGUP" if b3 == b"5" else "PGDN"
                return "ESC"

            # 读取完整 UTF-8 多字节字符（支持中文过滤输入！）
            buf = b1
            first = b1[0]
            need = 0
            if (first & 0xE0) == 0xC0:
                need = 1
            elif (first & 0xF0) == 0xE0:
                need = 2
            elif (first & 0xF8) == 0xF0:
                need = 3
            if need:
                buf += os.read(self._fd, need)
            try:
                return buf.decode("utf-8", errors="ignore")
            except Exception:
                return None


class K9sTUI:
    """k9s 风格的 Cline Session Finder 交互界面"""

    def __init__(self, initial_keyword="", here=False, include_all=False, start_view="sessions", print_only=False, cache_path=SUMMARY_CACHE_PATH):
        self.cache_path = cache_path
        self.include_all = include_all
        self.here = here
        self.idle_only = False
        self.fav_only = False
        self.deep_query = ""
        self.filter_text = initial_keyword or ""
        self.cwd_drill = ""
        self.print_only = print_only

        # 视图模式: "sessions" | "dirs" | "describe" | "help"
        self.view = start_view
        self.prev_view = "sessions"
        self.show_preview = True

        # 输入模式: None | "filter" | "command" | "rename_summary" | "rename_tags"
        self.input_mode = None
        self.input_buf = ""
        self._rename_tmp_summary = ""

        # 列表状态
        self.all_sessions = []
        self.filtered = []
        self.dir_rows = []
        self.selected_idx = 0
        self.scroll_offset = 0
        self.describe_lines = []
        self.describe_scroll = 0
        self.digest_cache = {}

        # 状态提示
        self.status_msg = "就绪 | 按 / 过滤 · : 命令 · s 生成真实摘要 · Enter 自动 cd 恢复"
        self.status_kind = "info"
        self.chosen_session = None

        self.reload_data()

    def reload_data(self):
        self.all_sessions = load_sessions(include_all=self.include_all, cache_path=self.cache_path)
        self.apply_filters()

    def apply_filters(self):
        kw = self.deep_query or self.filter_text
        self.filtered = filter_sessions(
            self.all_sessions,
            keyword=kw,
            here=self.here,
            cwd_filter=self.cwd_drill,
            deep=bool(self.deep_query),
            idle_only=self.idle_only,
            fav_only=self.fav_only,
        )
        # 重建目录分组列表
        groups = {}
        for s in self.all_sessions:
            c = s.get("cwd") or "(未记录目录)"
            groups.setdefault(c, []).append(s)
        rows = []
        for cwd, items in groups.items():
            if self.filter_text and self.filter_text.lower() not in cwd.lower():
                continue
            rows.append({
                "cwd": cwd,
                "count": len(items),
                "idle": sum(1 for x in items if x.get("status") == "idle"),
                "latest": str(items[0].get("updatedAt", ""))[:16].replace("T", " "),
                "sample": display_title(items[0]),
            })
        rows.sort(key=lambda r: r["latest"], reverse=True)
        self.dir_rows = rows
        self._clamp_selection()

    def _current_items_len(self):
        return len(self.dir_rows) if self.view == "dirs" else len(self.filtered)

    def _clamp_selection(self):
        n = self._current_items_len()
        if n <= 0:
            self.selected_idx = 0
            self.scroll_offset = 0
        else:
            self.selected_idx = max(0, min(self.selected_idx, n - 1))

    def get_selected_session(self):
        if self.view in ("sessions", "describe") and 0 <= self.selected_idx < len(self.filtered):
            return self.filtered[self.selected_idx]
        return None

    def get_digest(self, session):
        sid = session["id"]
        if sid not in self.digest_cache:
            self.digest_cache[sid] = extract_session_digest(session.get("messagesPath", ""))
        return self.digest_cache[sid]

    def set_status(self, msg, kind="info"):
        self.status_msg = msg
        self.status_kind = kind

    # ---------- 渲染引擎（单帧整屏输出，零闪烁） ----------

    def render_frame(self, width, height):
        lines = []

        # 1. k9s 经典顶部信息头（4 行）
        scope_parts = []
        if self.cwd_drill:
            scope_parts.append(shorten_path(self.cwd_drill))
        elif self.here:
            scope_parts.append(f"here:{shorten_path(os.getcwd())}")
        else:
            scope_parts.append("all")
        if self.idle_only:
            scope_parts.append("idle")
        if self.fav_only:
            scope_parts.append("fav")
        scope_str = "+".join(scope_parts)

        idle_cnt = sum(1 for s in self.all_sessions if s.get("status") == "idle")
        sum_cnt = sum(1 for s in self.all_sessions if s.get("summary"))
        noise_str = "shown" if self.include_all else "hidden"
        flt_str = (f"deep:{self.deep_query}" if self.deep_query else (self.filter_text or "none"))

        left_rows = [
            f"{FG_ORANGE}Context:{RESET}  {FG_WHITE}{BOLD}Cline CLI{RESET} {FG_GRAY}(single-cline){RESET}",
            f"{FG_ORANGE}Scope:{RESET}    {FG_CYAN}{truncate_display(scope_str, 28)}{RESET}",
            f"{FG_ORANGE}Sessions:{RESET} {FG_WHITE}{len(self.all_sessions)}{RESET} total · {FG_GREEN}{idle_cnt} idle{RESET} · {FG_YELLOW}{sum_cnt} sum{RESET}",
            f"{FG_ORANGE}Filter:{RESET}   {FG_YELLOW}{truncate_display(flt_str, 18)}{RESET} {FG_GRAY}| Noise:{noise_str}{RESET}",
        ]
        mid_rows = [
            f"{FG_CYAN}<enter>{RESET} {FG_GRAY}Resume (cd+cline){RESET}",
            f"{FG_CYAN}<d>{RESET}     {FG_GRAY}Describe / Chat{RESET}",
            f"{FG_CYAN}<c>{RESET}     {FG_GRAY}Copy Resume Cmd{RESET}",
            f"{FG_CYAN}<v>{RESET}     {FG_GRAY}Toggle Preview{RESET}",
        ]
        right_rows = [
            f"{FG_CYAN}<s>{RESET} {FG_GRAY}LLM Summarize{RESET}   {FG_CYAN}</>{RESET} {FG_GRAY}Filter{RESET}",
            f"{FG_CYAN}<r>{RESET} {FG_GRAY}Rename / Tag{RESET}    {FG_CYAN}<:>{RESET} {FG_GRAY}Command{RESET}",
            f"{FG_CYAN}<p>{RESET} {FG_GRAY}Dirs View{RESET}       {FG_CYAN}<f>{RESET} {FG_GRAY}Favorite{RESET}",
            f"{FG_CYAN}<w>{RESET} {FG_GRAY}This Dir (.){RESET}    {FG_CYAN}<?>{RESET} {FG_GRAY}Help {FG_CYAN}<q>{RESET}{FG_GRAY}Quit{RESET}",
        ]
        logo_rows = [
            f"{FG_CYAN}{BOLD} ▄▀▀ ▄▀▀ █▀{RESET}",
            f"{FG_CYAN}{BOLD} █   ▀▄  █▀{RESET}",
            f"{FG_YELLOW}{BOLD}  ▀▀ ▀▀  ▀ {RESET}",
            f"{FG_GRAY} k9s-style {RESET}",
        ]

        c1 = min(40, max(34, width // 3))
        c2 = 26 if width >= 98 else 0
        c4 = 12 if width >= 114 else 0
        c3 = max(0, width - c1 - c2 - c4)

        for i in range(4):
            row = fit_ansi(left_rows[i], c1)
            if c2:
                row += fit_ansi(mid_rows[i], c2)
            if c3 >= 22:
                row += fit_ansi(right_rows[i], c3)
            if c4:
                row += fit_ansi(logo_rows[i], c4)
            lines.append(clip_ansi(row, width))

        # 2. 命令栏 / 过滤栏 / 重命名输入框（1 行，按需显示）
        if self.input_mode is not None:
            if self.input_mode == "filter":
                prompt_tag = f"{FG_CYAN}{BOLD} / {RESET}"
                hint = f"{FG_GRAY} (回车确认 · Esc 清除){RESET}"
            elif self.input_mode == "command":
                prompt_tag = f"{FG_ORANGE}{BOLD} : {RESET}"
                hint = f"{FG_GRAY} (dirs | here | idle | fav | all | deep <词> | summarize | q){RESET}"
            elif self.input_mode == "rename_summary":
                prompt_tag = f"{FG_YELLOW}{BOLD} 摘要> {RESET}"
                hint = f"{FG_GRAY} (回车进入标签 · Esc 取消){RESET}"
            else:
                prompt_tag = f"{FG_YELLOW}{BOLD} 标签> {RESET}"
                hint = f"{FG_GRAY} (逗号分隔，回车保存 · Esc 取消){RESET}"
            box_inner = f"{prompt_tag}{FG_WHITE}{self.input_buf}█{RESET}{hint}"
            lines.append(f"{FG_ORANGE}▶{RESET} " + pad_display(box_inner, width - 2))

        # 剩余高度分配给主面板 + 底部预览 + 1 行状态面包屑
        remaining = max(6, height - len(lines) - 1)

        if self.view == "help":
            lines.extend(self._render_help_panel(width, remaining))
        elif self.view == "describe":
            lines.extend(self._render_describe_panel(width, remaining))
        elif self.view == "dirs":
            lines.extend(self._render_dirs_panel(width, remaining))
        else:
            preview_h = 0
            if self.show_preview and remaining >= 14:
                preview_h = min(9, max(6, remaining // 3))
            table_h = remaining - preview_h
            lines.extend(self._render_sessions_panel(width, table_h))
            if preview_h > 0:
                lines.extend(self._render_preview_drawer(width, preview_h))

        # 3. 底部 k9s 面包屑状态栏（1 行）
        lines.append(self._render_bottom_bar(width))

        # 保证总行数精确等于 height
        lines = lines[:height]
        while len(lines) < height:
            lines.append(" " * width)

        return "\x1b[H" + "\r\n".join(line + "\x1b[K" for line in lines)

    def _box_top(self, title, width):
        inner = max(2, width - 2)
        t_clean = f" {title} "
        tw = display_width(t_clean)
        if tw >= inner:
            t_clean = truncate_display(t_clean, inner)
            tw = display_width(t_clean)
        left_n = (inner - tw) // 2
        right_n = inner - tw - left_n
        return f"{FG_BORDER}┌{'─' * left_n}{FG_CYAN}{BOLD}{t_clean}{RESET}{FG_BORDER}{'─' * right_n}┐{RESET}"

    def _box_bottom(self, width):
        return f"{FG_BORDER}└{'─' * max(2, width - 2)}┘{RESET}"

    def _box_row(self, content, width, selected=False):
        inner = max(2, width - 2)
        if selected:
            plain = _ANSI_RE.sub("", content)
            padded = pad_display(truncate_display(plain, inner), inner)
            return f"{FG_BORDER}│{RESET}{BG_SEL}{BOLD}{padded}{RESET}{FG_BORDER}│{RESET}"
        return f"{FG_BORDER}│{RESET}{fit_ansi(content, inner)}{FG_BORDER}│{RESET}"

    def _render_sessions_panel(self, width, height):
        scope_label = shorten_path(self.cwd_drill) if self.cwd_drill else ("here" if self.here else "all")
        title = f"Sessions({scope_label})[{len(self.filtered)}]"
        out = [self._box_top(title, width)]
        inner = max(20, width - 2)

        # 动态列宽分配
        w_fav = 2
        w_st = 7
        w_dt = 12
        w_mod = 12 if inner >= 92 else 0
        w_cwd = min(30, max(16, inner // 4))
        gaps = 4 + (1 if w_mod else 0)
        w_sum = max(14, inner - w_fav - w_st - w_dt - w_mod - w_cwd - gaps)

        hdr = (
            f"{FG_GRAY}{BOLD}"
            + pad_display("★", w_fav) + " "
            + pad_display("STATUS", w_st) + " "
            + pad_display("UPDATED", w_dt) + " "
            + pad_display("DIRECTORY (CWD)", w_cwd) + " "
            + (pad_display("MODEL", w_mod) + " " if w_mod else "")
            + pad_display("SUMMARY / TAGS", w_sum)
            + RESET
        )
        out.append(self._box_row(hdr, width))

        body_rows = max(1, height - 3)
        if self.selected_idx < self.scroll_offset:
            self.scroll_offset = self.selected_idx
        elif self.selected_idx >= self.scroll_offset + body_rows:
            self.scroll_offset = self.selected_idx - body_rows + 1

        if not self.filtered:
            out.append(self._box_row(f" {FG_GRAY}未找到匹配的会话（按 a 切换测试会话，按 / 修改过滤，或运行 s 生成摘要）{RESET}", width))
            for _ in range(body_rows - 1):
                out.append(self._box_row("", width))
        else:
            visible = self.filtered[self.scroll_offset:self.scroll_offset + body_rows]
            for offset, s in enumerate(visible):
                real_idx = self.scroll_offset + offset
                is_sel = (real_idx == self.selected_idx)

                fav_s = f"{FG_YELLOW}★{RESET}" if s.get("favorite") else " "
                st_raw = s.get("status") or "done"
                if st_raw == "idle":
                    st_s = f"{FG_GREEN}● idle{RESET}"
                else:
                    st_s = f"{FG_GRAY}{truncate_display(st_raw, w_st)}{RESET}"
                dt_s = f"{FG_GRAY}{str(s.get('updatedAt', ''))[5:16].replace('T', ' ')}{RESET}"
                cwd_s = f"{FG_BLUE}{truncate_display(shorten_path(s.get('cwd', '')), w_cwd)}{RESET}"
                mod_s = f"{FG_MAGENTA}{truncate_display(s.get('model') or '-', w_mod)}{RESET}" if w_mod else ""

                if s.get("summary"):
                    tags = (" #" + " #".join(s["tags"][:2])) if s.get("tags") else ""
                    sum_plain = truncate_display(s["summary"] + tags, w_sum)
                    sum_s = f"{FG_WHITE}{sum_plain}{RESET}"
                else:
                    raw_t = truncate_display("[待总结] " + (s.get("rawTitle") or ""), w_sum)
                    sum_s = f"{FG_GRAY}{raw_t}{RESET}"

                row = (
                    pad_display(fav_s, w_fav) + " "
                    + pad_display(st_s, w_st) + " "
                    + pad_display(dt_s, w_dt) + " "
                    + pad_display(cwd_s, w_cwd) + " "
                    + (pad_display(mod_s, w_mod) + " " if w_mod else "")
                    + pad_display(sum_s, w_sum)
                )
                out.append(self._box_row(row, width, selected=is_sel))

            for _ in range(body_rows - len(visible)):
                out.append(self._box_row("", width))

        out.append(self._box_bottom(width))
        return out

    def _render_preview_drawer(self, width, height):
        s = self.get_selected_session()
        title = f"Preview [{s['id']}]" if s else "Preview"
        out = [self._box_top(title, width)]
        inner = max(20, width - 4)
        body_h = max(1, height - 2)

        if not s:
            out.append(self._box_row(f" {FG_GRAY}选择上方一条会话查看工作目录、真实摘要与关键对话{RESET}", width))
            for _ in range(body_h - 1):
                out.append(self._box_row("", width))
            out.append(self._box_bottom(width))
            return out

        digest = self.get_digest(s)
        summary_txt = s["summary"] if s.get("summary") else build_heuristic_summary(s, digest)
        sum_tag = f"{FG_GREEN}[{s.get('summarySource') or 'cached'}]{RESET}" if s.get("summary") else f"{FG_YELLOW}[智能预览·按s用LLM总结]{RESET}"
        files = s.get("touchedFiles") or digest.get("touchedFiles") or []
        turns = digest.get("userTurns") or []
        last_u = re.sub(r"\s+", " ", turns[-1]).strip() if turns else ""
        last_a = re.sub(r"\s+", " ", digest.get("lastAssistant") or "").strip()

        preview_lines = [
            f" {FG_ORANGE}CWD:{RESET}  {FG_BLUE}{truncate_display(s.get('cwd') or '(未记录)', inner - 7)}{RESET}",
            f" {FG_ORANGE}摘要:{RESET} {FG_WHITE}{BOLD}{truncate_display(summary_txt, inner - 26)}{RESET} {sum_tag}",
            f" {FG_ORANGE}文件:{RESET} {FG_CYAN}{truncate_display(', '.join(files[:6]) or '(无工具文件记录)', inner - 7)}{RESET}",
            f" {FG_ORANGE}命令:{RESET} {FG_GRAY}{truncate_display(build_resume_command(s['id'], s.get('cwd', '')), inner - 7)}{RESET}",
        ]
        if last_u:
            preview_lines.append(f" {FG_CYAN}用户:{RESET} {FG_WHITE}{truncate_display(last_u, inner - 7)}{RESET}")
        if last_a:
            preview_lines.append(f" {FG_GREEN}助手:{RESET} {FG_GRAY}{truncate_display(last_a, inner - 7)}{RESET}")

        for i in range(body_h):
            out.append(self._box_row(preview_lines[i] if i < len(preview_lines) else "", width))

        out.append(self._box_bottom(width))
        return out

    def _render_dirs_panel(self, width, height):
        out = [self._box_top(f"Directories[{len(self.dir_rows)}] (回车进入目录 · Esc 返回)", width)]
        inner = max(20, width - 2)
        w_cnt = 6
        w_idle = 6
        w_dt = 12
        w_cwd = min(44, max(20, inner // 2))
        w_sam = max(12, inner - w_cnt - w_idle - w_dt - w_cwd - 4)

        hdr = (
            f"{FG_GRAY}{BOLD}"
            + pad_display("COUNT", w_cnt) + " "
            + pad_display("IDLE", w_idle) + " "
            + pad_display("LATEST", w_dt) + " "
            + pad_display("DIRECTORY (CWD)", w_cwd) + " "
            + pad_display("LATEST SESSION", w_sam)
            + RESET
        )
        out.append(self._box_row(hdr, width))

        body_rows = max(1, height - 3)
        if self.selected_idx < self.scroll_offset:
            self.scroll_offset = self.selected_idx
        elif self.selected_idx >= self.scroll_offset + body_rows:
            self.scroll_offset = self.selected_idx - body_rows + 1

        visible = self.dir_rows[self.scroll_offset:self.scroll_offset + body_rows]
        for offset, r in enumerate(visible):
            is_sel = (self.scroll_offset + offset == self.selected_idx)
            idle_s = f"{FG_GREEN}{r['idle']}{RESET}" if r["idle"] else f"{FG_GRAY}0{RESET}"
            row = (
                pad_display(f"{FG_WHITE}{r['count']}{RESET}", w_cnt) + " "
                + pad_display(idle_s, w_idle) + " "
                + pad_display(f"{FG_GRAY}{r['latest'][5:]}{RESET}", w_dt) + " "
                + pad_display(f"{FG_BLUE}{truncate_display(shorten_path(r['cwd']), w_cwd)}{RESET}", w_cwd) + " "
                + pad_display(f"{FG_WHITE}{truncate_display(r['sample'], w_sam)}{RESET}", w_sam)
            )
            out.append(self._box_row(row, width, selected=is_sel))

        for _ in range(body_rows - len(visible)):
            out.append(self._box_row("", width))

        out.append(self._box_bottom(width))
        return out

    def _build_describe_lines(self, s, inner_w):
        digest = self.get_digest(s)
        lines = [
            f"{FG_ORANGE}Session ID :{RESET} {FG_WHITE}{s['id']}{RESET}",
            f"{FG_ORANGE}工作目录   :{RESET} {FG_BLUE}{s.get('cwd') or '(未记录)'}{RESET}",
            f"{FG_ORANGE}状态 / 模型:{RESET} {FG_GREEN}{s.get('status')}{RESET} | {FG_MAGENTA}{s.get('model') or '-'}{RESET} | {FG_GRAY}{s.get('updatedAt', '')[:19].replace('T', ' ')}{RESET}",
            f"{FG_ORANGE}真实摘要   :{RESET} {FG_YELLOW}{s.get('summary') or build_heuristic_summary(s, digest)}{RESET}",
            f"{FG_ORANGE}原始标题   :{RESET} {FG_GRAY}{s.get('rawTitle') or '-'}{RESET}",
            f"{FG_ORANGE}标签       :{RESET} {FG_CYAN}{', '.join(s.get('tags') or []) or '(无)'}{RESET}",
            f"{FG_ORANGE}涉及文件   :{RESET} {FG_CYAN}{', '.join(s.get('touchedFiles') or digest.get('touchedFiles') or []) or '(无)'}{RESET}",
            f"{FG_ORANGE}恢复命令   :{RESET} {FG_WHITE}{build_resume_command(s['id'], s.get('cwd', ''))}{RESET}",
            f"{FG_BORDER}{'─' * max(10, inner_w - 2)}{RESET}",
        ]
        conv = digest.get("conversation") or []
        if not conv:
            lines.append(f"{FG_GRAY}(未读取到对话文本内容){RESET}")
        else:
            for role_lbl, txt in conv:
                color = FG_CYAN if role_lbl.startswith("USER") else FG_GREEN
                lines.append(f"{color}{BOLD}▸ {role_lbl}{RESET}")
                for wl in wrap_display(txt, max(20, inner_w - 4)):
                    lines.append(f"  {FG_WHITE}{wl}{RESET}")
                lines.append("")
        return lines

    def _render_describe_panel(self, width, height):
        s = self.get_selected_session()
        sid = s["id"] if s else ""
        out = [self._box_top(f"Describe [{sid}] (j/k/PgDn 滚动 · Enter 直接恢复 · Esc 返回)", width)]
        body_h = max(1, height - 2)
        if not self.describe_lines and s:
            self.describe_lines = self._build_describe_lines(s, width - 4)
        max_scroll = max(0, len(self.describe_lines) - body_h)
        self.describe_scroll = max(0, min(self.describe_scroll, max_scroll))
        chunk = self.describe_lines[self.describe_scroll:self.describe_scroll + body_h]
        for ln in chunk:
            out.append(self._box_row(" " + ln, width))
        for _ in range(body_h - len(chunk)):
            out.append(self._box_row("", width))
        out.append(self._box_bottom(width))
        return out

    def _render_help_panel(self, width, height):
        out = [self._box_top("Help - k9s 快捷键与命令速查 (Esc / ? 返回)", width)]
        help_rows = [
            f" {FG_YELLOW}{BOLD}导航与视图{RESET}",
            f"   {FG_CYAN}j / k / ↑ / ↓{RESET}   上下移动光标          {FG_CYAN}g / G{RESET}         跳到顶部 / 底部",
            f"   {FG_CYAN}Ctrl-d / Ctrl-u{RESET} 半页下翻 / 上翻       {FG_CYAN}v{RESET}             切换底部实时预览抽屉",
            f"   {FG_CYAN}d{RESET}               进入全屏详情/对话视图 {FG_CYAN}p{RESET}             切换「按目录分组」视图",
            f"   {FG_CYAN}w{RESET}               切换「仅当前目录 (.)」{FG_CYAN}a{RESET}             切换显示/隐藏 /tmp 测试会话",
            "",
            f" {FG_YELLOW}{BOLD}会话操作{RESET}",
            f"   {FG_CYAN}Enter{RESET}           自动 cd 到原目录并执行 cline --id <id> 恢复会话",
            f"   {FG_CYAN}s{RESET}               调用本机 cline CLI (LLM) 为当前选中会话生成真实摘要与标签",
            f"   {FG_CYAN}r{RESET}               手动编辑当前会话的自定义摘要与标签（存入 ~/.cline-session-finder）",
            f"   {FG_CYAN}f{RESET}               收藏/取消收藏当前会话（置顶展示）",
            f"   {FG_CYAN}c{RESET}               复制 `cd <cwd> && cline --id <id>` 恢复命令到剪贴板",
            f"   {FG_CYAN}R{RESET}               重新扫描磁盘与 `cline history --json` 刷新列表",
            "",
            f" {FG_YELLOW}{BOLD}经典 k9s 命令模式 (按 : 触发) 与过滤 (按 / 触发){RESET}",
            f"   {FG_ORANGE}:dirs{RESET}           按工作目录分组浏览     {FG_ORANGE}:sessions{RESET}     回到全部会话表",
            f"   {FG_ORANGE}:here{RESET}           仅看当前目录会话       {FG_ORANGE}:idle{RESET}         仅看活跃 (idle) 会话",
            f"   {FG_ORANGE}:fav{RESET}            仅看收藏会话           {FG_ORANGE}:all{RESET}          重置所有过滤条件",
            f"   {FG_ORANGE}:deep <关键词>{RESET}  全文搜索对话正文       {FG_ORANGE}:summarize{RESET}    总结当前会话（:summarize 5 总结前5条）",
            f"   {FG_ORANGE}:q / :quit{RESET}      退出 csf",
        ]
        body_h = max(1, height - 2)
        for i in range(body_h):
            out.append(self._box_row(help_rows[i] if i < len(help_rows) else "", width))
        out.append(self._box_bottom(width))
        return out

    def _render_bottom_bar(self, width):
        crumbs = f"{BG_CRUMB}{BOLD} {self.view} {RESET}"
        if self.cwd_drill:
            crumbs += f" {FG_GRAY}>{RESET} {BG_CRUMB} {shorten_path(self.cwd_drill)} {RESET}"
        elif self.here:
            crumbs += f" {FG_GRAY}>{RESET} {BG_CRUMB} . {RESET}"
        if self.deep_query:
            crumbs += f" {FG_GRAY}>{RESET} {FG_ORANGE}deep:{self.deep_query}{RESET}"

        msg_color = FG_GREEN if self.status_kind == "ok" else (FG_ORANGE if self.status_kind == "warn" else FG_GRAY)
        right_tag = f"{FG_GRAY}csf · 只读保护{RESET}"
        avail = max(10, width - display_width(crumbs) - display_width(right_tag) - 4)
        msg_str = f"  {msg_color}{truncate_display(self.status_msg, avail)}{RESET}"
        gap = max(1, width - display_width(crumbs) - display_width(msg_str) - display_width(right_tag))
        return f"{BG_BAR}{crumbs}{msg_str}{' ' * gap}{right_tag}{RESET}"

    # ---------- 交互事件处理 ----------

    def execute_command(self, raw_cmd, term=None):
        cmd_s = raw_cmd.strip()
        if not cmd_s:
            return False
        parts = cmd_s.split(None, 1)
        head = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if head in ("q", "quit", "exit"):
            return True
        if head in ("dirs", "dir", "d"):
            self.view = "dirs"
            self.selected_idx = 0
            self.scroll_offset = 0
            self.set_status("已切换到目录分组视图，回车进入该目录")
        elif head in ("sessions", "s", "all"):
            self.view = "sessions"
            self.cwd_drill = ""
            self.here = False
            self.idle_only = False
            self.fav_only = False
            self.deep_query = ""
            self.filter_text = ""
            self.apply_filters()
            self.set_status("已重置过滤并回到全部会话")
        elif head == "here":
            self.view = "sessions"
            self.cwd_drill = ""
            self.here = True
            self.apply_filters()
            self.set_status(f"仅显示当前目录会话: {shorten_path(os.getcwd())}")
        elif head == "idle":
            self.view = "sessions"
            self.idle_only = not self.idle_only
            self.apply_filters()
            self.set_status("已过滤: 仅活跃(idle)会话" if self.idle_only else "已取消 idle 过滤")
        elif head == "fav":
            self.view = "sessions"
            self.fav_only = not self.fav_only
            self.apply_filters()
            self.set_status("已过滤: 仅收藏会话" if self.fav_only else "已取消收藏过滤")
        elif head == "deep":
            self.view = "sessions"
            self.deep_query = arg
            self.apply_filters()
            self.set_status(f"全文搜索 '{arg}' 命中 {len(self.filtered)} 条" if arg else "已清除全文搜索", "ok")
        elif head in ("summarize", "sum"):
            if arg.isdigit():
                n = int(arg)
                targets = [s for s in self.filtered if not s.get("summary")][:max(1, n)]
                self._run_summarize_batch(targets, term)
            else:
                s = self.get_selected_session()
                if s:
                    self._run_summarize_batch([s], term)
        elif head == "help":
            self.prev_view = self.view
            self.view = "help"
        else:
            self.set_status(f"未知命令 :{cmd_s}（按 ? 查看支持的命令）", "warn")
        return False

    def _run_summarize_batch(self, targets, term=None):
        if not targets:
            self.set_status("没有需要总结的会话", "warn")
            return
        ok = 0
        for idx, s in enumerate(targets, 1):
            self.set_status(f"⏳ [{idx}/{len(targets)}] 正在调用 cline CLI 总结 {s['id']} ...", "warn")
            if term is not None:
                w, h = term.get_size()
                sys.stdout.write(self.render_frame(w, h))
                sys.stdout.flush()
            summary, _, source = summarize_one_session(s, cache_path=self.cache_path)
            if source == "cline-llm":
                ok += 1
        self.apply_filters()
        if len(targets) == 1:
            self.set_status(f"摘要已更新 ({targets[0]['summarySource']}): {targets[0]['summary']}", "ok")
        else:
            self.set_status(f"批量总结完成：LLM 精准 {ok}/{len(targets)} 条", "ok")

    def handle_key(self, key, term=None):
        """处理按键事件，返回 True 表示退出 TUI"""
        if key == "CTRL_C":
            return True

        # 1) 输入模式处理（/ 过滤、: 命令、r 重命名）
        if self.input_mode is not None:
            if key == "ESC":
                if self.input_mode == "filter":
                    self.filter_text = ""
                    self.deep_query = ""
                    self.apply_filters()
                    self.set_status("已清除过滤")
                self.input_mode = None
                self.input_buf = ""
                return False
            if key == "BACKSPACE":
                self.input_buf = self.input_buf[:-1]
                if self.input_mode == "filter":
                    self.filter_text = self.input_buf
                    self.apply_filters()
                return False
            if key == "ENTER":
                mode = self.input_mode
                val = self.input_buf.strip()
                self.input_mode = None
                self.input_buf = ""
                if mode == "filter":
                    self.filter_text = val
                    self.apply_filters()
                    self.set_status(f"过滤 '{val}' -> {self._current_items_len()} 条" if val else "已清除过滤")
                elif mode == "command":
                    return self.execute_command(val, term=term)
                elif mode == "rename_summary":
                    if val:
                        self._rename_tmp_summary = val
                        s = self.get_selected_session()
                        self.input_mode = "rename_tags"
                        self.input_buf = ",".join(s.get("tags") or []) if s else ""
                elif mode == "rename_tags":
                    s = self.get_selected_session()
                    if s:
                        cache = load_summary_cache(self.cache_path)
                        entry = cache.get(s["id"], {})
                        entry["summary"] = self._rename_tmp_summary
                        entry["tags"] = [t.strip() for t in val.split(",") if t.strip()]
                        entry["source"] = "manual"
                        entry["cwd"] = s.get("cwd", "")
                        entry["updated_at"] = datetime.now().isoformat(timespec="seconds")
                        cache[s["id"]] = entry
                        save_summary_cache(cache, self.cache_path)
                        s["summary"] = entry["summary"]
                        s["tags"] = entry["tags"]
                        s["summarySource"] = "manual"
                        self.apply_filters()
                        self.set_status(f"已保存摘要: {entry['summary']}", "ok")
                return False
            if isinstance(key, str) and len(key) == 1 and ord(key) >= 32:
                self.input_buf += key
                if self.input_mode == "filter":
                    self.filter_text = self.input_buf
                    self.apply_filters()
            return False

        # 2) Help 视图
        if self.view == "help":
            if key in ("ESC", "?", "q"):
                self.view = self.prev_view
            return False

        # 3) Describe 全屏详情视图
        if self.view == "describe":
            if key in ("ESC", "q", "d"):
                self.view = "sessions"
                self.describe_lines = []
                self.describe_scroll = 0
            elif key in ("j", "DOWN"):
                self.describe_scroll += 1
            elif key in ("k", "UP"):
                self.describe_scroll = max(0, self.describe_scroll - 1)
            elif key in ("PGDN", "CTRL_D", " "):
                self.describe_scroll += 12
            elif key in ("PGUP", "CTRL_U"):
                self.describe_scroll = max(0, self.describe_scroll - 12)
            elif key == "g":
                self.describe_scroll = 0
            elif key == "G":
                self.describe_scroll = max(0, len(self.describe_lines) - 10)
            elif key == "ENTER":
                s = self.get_selected_session()
                if s:
                    self.chosen_session = s
                    return True
            return False

        # 4) 全局快捷键（Sessions / Dirs 视图）
        if key == "q":
            return True
        if key == "ESC":
            if self.view == "dirs":
                self.view = "sessions"
                self._clamp_selection()
                self.set_status("返回会话列表")
            elif self.cwd_drill:
                self.cwd_drill = ""
                self.apply_filters()
                self.set_status("已退出目录筛选")
            elif self.filter_text or self.deep_query or self.here or self.idle_only or self.fav_only:
                self.filter_text = ""
                self.deep_query = ""
                self.here = False
                self.idle_only = False
                self.fav_only = False
                self.apply_filters()
                self.set_status("已清除所有筛选条件")
            return False
        if key == "?":
            self.prev_view = self.view
            self.view = "help"
            return False
        if key == "/":
            self.input_mode = "filter"
            self.input_buf = self.filter_text
            return False
        if key == ":":
            self.input_mode = "command"
            self.input_buf = ""
            return False

        # 导航键
        n = self._current_items_len()
        if key in ("j", "DOWN") and n:
            self.selected_idx = min(n - 1, self.selected_idx + 1)
        elif key in ("k", "UP") and n:
            self.selected_idx = max(0, self.selected_idx - 1)
        elif key in ("PGDN", "CTRL_D") and n:
            self.selected_idx = min(n - 1, self.selected_idx + 10)
        elif key in ("PGUP", "CTRL_U") and n:
            self.selected_idx = max(0, self.selected_idx - 10)
        elif key == "g" and n:
            self.selected_idx = 0
        elif key == "G" and n:
            self.selected_idx = n - 1

        # 视图切换
        elif key == "p":
            if self.view == "dirs":
                self.view = "sessions"
            else:
                self.view = "dirs"
                self.selected_idx = 0
                self.scroll_offset = 0
            self.set_status("目录分组视图" if self.view == "dirs" else "会话列表视图")
        elif key == "v":
            self.show_preview = not self.show_preview
            self.set_status("已展开底部预览" if self.show_preview else "已收起底部预览")
        elif key == "w":
            self.view = "sessions"
            self.cwd_drill = ""
            self.here = not self.here
            self.apply_filters()
            self.set_status(f"仅看当前目录: {shorten_path(os.getcwd())}" if self.here else "显示全部目录会话")
        elif key == "a":
            self.include_all = not self.include_all
            self.reload_data()
            self.set_status("已显示全部（含 /tmp 测试与 Subagent）" if self.include_all else "已隐藏 /tmp 测试与非交互会话")
        elif key == "R":
            self.digest_cache.clear()
            self.reload_data()
            self.set_status(f"已刷新，共加载 {len(self.all_sessions)} 条会话", "ok")

        # 回车动作
        elif key == "ENTER":
            if self.view == "dirs":
                if 0 <= self.selected_idx < len(self.dir_rows):
                    self.cwd_drill = self.dir_rows[self.selected_idx]["cwd"]
                    self.here = False
                    self.view = "sessions"
                    self.selected_idx = 0
                    self.scroll_offset = 0
                    self.apply_filters()
                    self.set_status(f"已进入目录: {shorten_path(self.cwd_drill)} ({len(self.filtered)} 条)")
            else:
                s = self.get_selected_session()
                if s:
                    self.chosen_session = s
                    return True

        # 会话专属动作
        elif key == "d" and self.view == "sessions":
            s = self.get_selected_session()
            if s:
                self.describe_lines = []
                self.describe_scroll = 0
                self.view = "describe"
        elif key == "c" and self.view == "sessions":
            s = self.get_selected_session()
            if s:
                cmd = build_resume_command(s["id"], s.get("cwd", ""))
                copy_to_clipboard(cmd)
                self.set_status(f"已复制恢复命令: {cmd}", "ok")
        elif key == "f" and self.view == "sessions":
            s = self.get_selected_session()
            if s:
                next_fav = not s.get("favorite", False)
                cache = load_summary_cache(self.cache_path)
                entry = cache.get(s["id"], {})
                entry["favorite"] = next_fav
                entry.setdefault("cwd", s.get("cwd", ""))
                cache[s["id"]] = entry
                save_summary_cache(cache, self.cache_path)
                s["favorite"] = next_fav
                self.all_sessions.sort(key=lambda x: (1 if x.get("favorite") else 0, str(x.get("updatedAt", ""))), reverse=True)
                self.apply_filters()
                self.set_status("★ 已收藏并置顶" if next_fav else "已取消收藏", "ok")
        elif key == "r" and self.view == "sessions":
            s = self.get_selected_session()
            if s:
                self.input_mode = "rename_summary"
                self.input_buf = s.get("summary") or ""
        elif key == "s" and self.view == "sessions":
            s = self.get_selected_session()
            if s:
                self._run_summarize_batch([s], term=term)

        return False

    def run(self):
        with RawTerminal() as term:
            last_size = (0, 0)
            dirty = True
            while True:
                w, h = term.get_size()
                if (w, h) != last_size or term.resized:
                    term.resized = False
                    last_size = (w, h)
                    dirty = True
                if dirty:
                    sys.stdout.write(self.render_frame(w, h))
                    sys.stdout.flush()
                    dirty = False
                key = term.read_key(timeout=0.15)
                if key is not None:
                    should_exit = self.handle_key(key, term=term)
                    dirty = True
                    if should_exit:
                        break
        return self.chosen_session


# ==========================================
# 6. 非交互子命令（保留脚本自动化能力）
# ==========================================

def cmd_summarize(args):
    sessions = load_sessions(include_all=args.all)
    cache = load_summary_cache()
    targets = []
    for s in sessions:
        sid = s["id"]
        entry = cache.get(sid, {})
        needs = args.force or not entry.get("summary") or (s.get("mtime", 0) > float(entry.get("mtime", 0)) + 1.0)
        if args.here and not _is_under_cwd(s.get("cwd", ""), os.getcwd()):
            continue
        if needs:
            targets.append(s)

    if args.limit > 0:
        targets = targets[:args.limit]

    if not targets:
        print("所有符合条件的会话都已有最新摘要缓存（如需强制重算请加 --force）。")
        return

    print(f"准备使用 cline CLI 为 {len(targets)} 条会话生成真实摘要（临时目录隔离，不污染项目）...")
    ok_cnt = 0
    for idx, s in enumerate(targets, 1):
        sid = s["id"]
        print(f"[{idx}/{len(targets)}] {sid} ({shorten_path(s.get('cwd', ''))}) ...", end=" ", flush=True)
        summary, _, source = summarize_one_session(
            s,
            model=args.model or "",
            cline_cmd=args.cline_cmd or "",
            heuristic_only=args.heuristic_only,
        )
        if source == "cline-llm":
            ok_cnt += 1
            print(f"OK -> {summary}")
        else:
            print(f"降级启发式 -> {summary}")

    print(f"\n完成！LLM 精准总结 {ok_cnt}/{len(targets)} 条，缓存已保存至 {SUMMARY_CACHE_PATH}")


def cmd_rename(args):
    cache = load_summary_cache()
    sid = args.session_id.strip()
    entry = cache.get(sid, {})
    entry["summary"] = args.summary.strip()
    if args.tags:
        entry["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
    entry["source"] = "manual"
    entry["updated_at"] = datetime.now().isoformat(timespec="seconds")
    cache[sid] = entry
    save_summary_cache(cache)
    print(f"已更新会话 {sid} 摘要 -> {entry['summary']}")


def cmd_preview(args):
    sessions = load_sessions(include_all=True)
    target = next((s for s in sessions if s["id"] == args.session_id), None)
    if not target:
        print(f"未找到会话: {args.session_id}")
        sys.exit(1)
    digest = extract_session_digest(target.get("messagesPath", ""))
    print("=" * 72)
    print(f"Session ID : {target['id']}")
    print(f"工作目录   : {target.get('cwd') or '(未记录)'}")
    print(f"真实摘要   : {target.get('summary') or build_heuristic_summary(target, digest)}")
    print(f"原始标题   : {target.get('rawTitle') or '-'}")
    print(f"恢复命令   : {build_resume_command(target['id'], target.get('cwd', ''))}")
    print("=" * 72)


# ==========================================
# 6.5 Cline TaskComplete Hook 子系统（异步防递归写入摘要缓存）
# ==========================================

def get_self_cmd():
    """返回调用当前 csf 自身的命令列表（自动兼容 PyInstaller 单文件二进制与 python 脚本）"""
    if getattr(sys, "frozen", False):
        return [os.path.abspath(sys.executable)]
    return [sys.executable, os.path.abspath(__file__)]


def _append_hook_log(msg, log_path=HOOK_LOG_PATH):
    try:
        p = Path(log_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        # 超过 200KB 时仅保留后半段，避免日志无限增长
        if p.exists() and p.stat().st_size > 200 * 1024:
            tail = p.read_text(encoding="utf-8", errors="ignore")[-80000:]
            p.write_text(tail, encoding="utf-8")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with p.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def _extract_hook_payload(raw_text):
    """宽容解析 Cline TaskComplete Hook 传入的 stdin JSON，返回 (session_id, cwd)"""
    sid = ""
    cwd = ""
    if raw_text and raw_text.strip():
        try:
            data = json.loads(raw_text)
            if isinstance(data, dict):
                for k in ("sessionId", "session_id", "taskId", "task_id", "id"):
                    if data.get(k):
                        sid = str(data[k]).strip()
                        break
                if not sid and isinstance(data.get("taskComplete"), dict):
                    tc = data["taskComplete"]
                    for k in ("sessionId", "session_id", "taskId", "task_id"):
                        if tc.get(k):
                            sid = str(tc[k]).strip()
                            break
                if data.get("cwd"):
                    cwd = str(data["cwd"]).strip()
                elif data.get("workspaceRoot"):
                    cwd = str(data["workspaceRoot"]).strip()
                elif isinstance(data.get("workspaceRoots"), list) and data["workspaceRoots"]:
                    cwd = str(data["workspaceRoots"][0]).strip()
        except Exception:
            pass
    if not cwd:
        cwd = os.getcwd()
    return sid, cwd


def _acquire_session_lock(lock_key, lock_dir=HOOK_LOCK_DIR, stale_seconds=180):
    """按 sessionId/cwd 获取轻量文件锁，防止同一会话并发重复总结"""
    safe_key = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(lock_key or "latest"))[:80]
    ldir = Path(lock_dir)
    ldir.mkdir(parents=True, exist_ok=True)
    lock_file = ldir / f"{safe_key}.lock"
    now = time.time()
    if lock_file.exists():
        try:
            age = now - lock_file.stat().st_mtime
            if age < stale_seconds:
                return None
            lock_file.unlink()
        except Exception:
            return None
    try:
        fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.close(fd)
        return lock_file
    except Exception:
        return None


def _release_session_lock(lock_file):
    if lock_file:
        try:
            Path(lock_file).unlink()
        except Exception:
            pass


def _default_hook_dir(workspace=False, custom_dir=""):
    if custom_dir:
        return Path(custom_dir).expanduser()
    if workspace:
        return Path(os.getcwd()) / ".clinerules" / "hooks"
    return Path.home() / "Documents" / "Cline" / "Hooks"


def _hook_file_path(hook_dir, target_os=None):
    sys_name = target_os or platform.system()
    filename = "TaskComplete.ps1" if sys_name == "Windows" else "TaskComplete"
    return Path(hook_dir) / filename


def _build_hook_script(self_cmd, model="", heuristic_only=False, target_os=None):
    sys_name = target_os or platform.system()
    extra_args = ["hook", "run"]
    if model:
        extra_args.extend(["--model", model])
    if heuristic_only:
        extra_args.append("--heuristic-only")

    if sys_name == "Windows":
        exe = self_cmd[0].replace('"', '`"')
        rest = " ".join(f'"{a}"' for a in (self_cmd[1:] + extra_args))
        return (
            f"{HOOK_MARKER}\r\n"
            "$ErrorActionPreference = 'SilentlyContinue'\r\n"
            "$inputText = [Console]::In.ReadToEnd()\r\n"
            f"$psi = New-Object System.Diagnostics.ProcessStartInfo\r\n"
            f"$psi.FileName = \"{exe}\"\r\n"
            f"$psi.Arguments = '{rest}'\r\n"
            "$psi.UseShellExecute = $false\r\n"
            "$psi.RedirectStandardInput = $true\r\n"
            "$psi.RedirectStandardOutput = $true\r\n"
            "$psi.CreateNoWindow = $true\r\n"
            "$p = [System.Diagnostics.Process]::Start($psi)\r\n"
            "$p.StandardInput.Write($inputText)\r\n"
            "$p.StandardInput.Close()\r\n"
            "$out = $p.StandardOutput.ReadToEnd()\r\n"
            "$p.WaitForExit(3000) | Out-Null\r\n"
            "if ($out) { Write-Output $out } else { Write-Output '{\"cancel\": false}' }\r\n"
        )
    else:
        cmd_str = " ".join(shlex.quote(x) for x in (self_cmd + extra_args))
        return (
            "#!/usr/bin/env bash\n"
            f"{HOOK_MARKER}\n"
            f"exec {cmd_str}\n"
        )


def cmd_hook_install(args):
    hook_dir = _default_hook_dir(workspace=args.workspace, custom_dir=args.dir or "")
    hook_path = _hook_file_path(hook_dir)
    if hook_path.exists() and not args.force:
        content = hook_path.read_text(encoding="utf-8", errors="ignore")
        if HOOK_MARKER not in content:
            print(f"[警告] 目标路径已存在非 csf 管理的 Hook: {hook_path}")
            print("为避免覆盖你的自定义 Hook，已中止安装（如需覆盖请加 --force）。")
            sys.exit(1)

    hook_dir.mkdir(parents=True, exist_ok=True)
    script = _build_hook_script(get_self_cmd(), model=args.model or "", heuristic_only=args.heuristic_only)
    hook_path.write_text(script, encoding="utf-8")
    if os.name != "nt":
        hook_path.chmod(0o755)

    scope = "工作区级 (.clinerules/hooks)" if args.workspace else "全局级"
    print(f"[OK] 已安装 Cline TaskComplete Hook ({scope}): {hook_path}")
    print("提示: 任务完成时将自动在后台异步生成并缓存摘要，不阻塞 Cline，且内置三重防递归保护。")


def cmd_hook_uninstall(args):
    hook_dir = _default_hook_dir(workspace=args.workspace, custom_dir=args.dir or "")
    hook_path = _hook_file_path(hook_dir)
    if not hook_path.exists():
        print(f"未发现 Hook 文件: {hook_path}")
        return
    content = hook_path.read_text(encoding="utf-8", errors="ignore")
    if HOOK_MARKER not in content and not args.force:
        print(f"[安全保护] {hook_path} 不是由 csf 安装的 Hook，拒绝删除（如确认删除请加 --force）。")
        sys.exit(1)
    hook_path.unlink()
    print(f"[OK] 已卸载 TaskComplete Hook: {hook_path}")


def cmd_hook_status(args):
    global_hook = _hook_file_path(_default_hook_dir(workspace=False))
    ws_hook = _hook_file_path(_default_hook_dir(workspace=True))
    print("=== Cline TaskComplete Hook 状态 ===")
    for label, p in (("全局 Hook", global_hook), ("当前目录 Hook", ws_hook)):
        if p.exists():
            managed = HOOK_MARKER in p.read_text(encoding="utf-8", errors="ignore")
            tag = "已安装 (csf 管理)" if managed else "已存在 (第三方自定义)"
            print(f"  {label}: {tag} -> {p}")
        else:
            print(f"  {label}: 未安装 ({p})")
    if HOOK_LOG_PATH.exists():
        print(f"\n=== 最近日志 ({HOOK_LOG_PATH}) ===")
        lines = HOOK_LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()
        for ln in lines[-10:]:
            print(" ", ln)
    else:
        print("\n暂无 Hook 运行日志。")


def cmd_hook_run(args):
    """Cline TaskComplete Hook 入口：快速读取 stdin，拉起后台 detached worker，30ms 内返回 {"cancel": false}"""
    raw = ""
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
    except Exception:
        raw = ""

    # 防递归守卫 1：环境变量守卫（csf 自身调用 cline 总结时自动跳过）
    if os.environ.get(HOOK_ENV_GUARD) == "1":
        print(json.dumps({"cancel": False}))
        return

    sid, cwd = _extract_hook_payload(raw)

    # 防递归守卫 2：临时总结目录或噪音目录直接跳过
    if is_noise_session(True, cwd):
        _append_hook_log(f"skip noise/tmp cwd={cwd} sid={sid}")
        print(json.dumps({"cancel": False}))
        return

    worker_cmd = get_self_cmd() + ["hook", "worker", "--session-id", sid, "--cwd", cwd]
    if args.model:
        worker_cmd.extend(["--model", args.model])
    if args.heuristic_only:
        worker_cmd.append("--heuristic-only")
    if args.delay is not None:
        worker_cmd.extend(["--delay", str(args.delay)])

    try:
        if args.sync:
            # 同步模式（仅供单测/调试）
            subprocess.run(worker_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            popen_kwargs = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
            }
            if os.name == "nt":
                detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                popen_kwargs["creationflags"] = detached | new_group | no_win
                popen_kwargs["close_fds"] = False
            else:
                popen_kwargs["start_new_session"] = True
            subprocess.Popen(worker_cmd, **popen_kwargs)
        _append_hook_log(f"dispatched async worker sid={sid or '(auto)'} cwd={cwd}")
    except Exception as e:
        _append_hook_log(f"dispatch failed: {e}")

    print(json.dumps({"cancel": False}))


def cmd_hook_worker(args):
    """后台异步 Worker：等待落盘 -> 加锁防重 -> 总结并原子写入 summaries.json"""
    if os.environ.get(HOOK_ENV_GUARD) == "1":
        return

    sid = (args.session_id or "").strip()
    cwd = (args.cwd or "").strip()
    if is_noise_session(True, cwd):
        return

    delay = float(args.delay if args.delay is not None else 1.0)
    if delay > 0:
        time.sleep(delay)

    sessions = load_sessions(include_all=False)
    target = None
    if sid:
        target = next((s for s in sessions if s["id"] == sid), None)
    if not target and cwd:
        # 若 Hook payload 未携带 sessionId，匹配该 cwd 下最新一条活跃/刚结束的会话
        target = next((s for s in sessions if _norm_path(s.get("cwd", "")) == _norm_path(cwd)), None)
    if not target and sessions:
        target = sessions[0]

    if not target:
        _append_hook_log(f"worker: no target session found (sid={sid}, cwd={cwd})")
        return

    lock_file = _acquire_session_lock(target["id"])
    if not lock_file:
        _append_hook_log(f"worker: skipped locked session {target['id']}")
        return

    try:
        cache = load_summary_cache()
        prev = cache.get(target["id"], {})
        if prev.get("source") == "manual" and prev.get("summary"):
            _append_hook_log(f"worker: preserved manual summary for {target['id']}")
            return
        if prev.get("summary") and target.get("mtime", 0) <= float(prev.get("mtime", 0)) + 1.0:
            _append_hook_log(f"worker: cache already up-to-date for {target['id']}")
            return

        summary, _, source = summarize_one_session(
            target,
            model=args.model or "",
            heuristic_only=args.heuristic_only,
            preserve_manual=True,
        )
        _append_hook_log(f"worker: summarized {target['id']} ({source}) -> {summary}")
    except Exception as e:
        _append_hook_log(f"worker: error summarizing {target['id']}: {e}")
    finally:
        _release_session_lock(lock_file)


# ==========================================
# 7. CLI 入口
# ==========================================

def build_parser():
    parser = argparse.ArgumentParser(
        prog="csf",
        description="Cline Session Finder (k9s 风格 TUI) - 替代原生 cline history：LLM 真实摘要 + 目录钻取 + 自动 cd 恢复",
    )
    sub = parser.add_subparsers(dest="cmd")

    p_find = sub.add_parser("find", help="启动 k9s 风格 TUI（默认命令，可省略 find 直接 csf [关键词]）")
    p_find.add_argument("keyword", nargs="?", default="", help="初始过滤关键词")
    p_find.add_argument("--here", "-.", action="store_true", help="仅显示当前目录及子目录下的会话")
    p_find.add_argument("--deep", "-d", action="store_true", help="同时全文搜索对话正文")
    p_find.add_argument("--list", "-l", action="store_true", help="纯文本列表输出，不进入 TUI")
    p_find.add_argument("--all", "-a", action="store_true", help="包含非交互测试会话与 Subagent")
    p_find.add_argument("--print-cmd", action="store_true", help="选中后仅打印恢复命令，不直接启动 cline")

    p_dirs = sub.add_parser("dirs", help="直接进入 k9s 目录分组视图")
    p_dirs.add_argument("--all", "-a", action="store_true", help="包含非交互测试会话与 Subagent")
    p_dirs.add_argument("--print-cmd", action="store_true", help="选中后仅打印恢复命令")

    p_sum = sub.add_parser("summarize", help="调用本机 cline CLI 批量为历史会话生成真实中文摘要与标签")
    p_sum.add_argument("--limit", "-n", type=int, default=15, help="本次最多总结条数（默认 15，0 表示全部）")
    p_sum.add_argument("--force", "-f", action="store_true", help="忽略已有缓存，强制重新总结")
    p_sum.add_argument("--here", "-.", action="store_true", help="仅总结当前目录下的会话")
    p_sum.add_argument("--model", "-m", default="", help="可选：指定用于总结的模型（透传给 cline -m）")
    p_sum.add_argument("--cline-cmd", default="", help="可选：自定义非交互 cline 调用前缀（也支持 CSF_CLINE_CMD）")
    p_sum.add_argument("--heuristic-only", action="store_true", help="不调用 LLM，仅用本地启发式快速填充摘要缓存")
    p_sum.add_argument("--all", "-a", action="store_true", help="包含测试会话")

    p_ren = sub.add_parser("rename", help="手动给指定会话设置真实摘要与标签")
    p_ren.add_argument("session_id", help="会话 ID")
    p_ren.add_argument("summary", help="自定义摘要")
    p_ren.add_argument("--tags", "-t", default="", help="标签（逗号分隔）")

    p_pre = sub.add_parser("preview", help="纯文本预览指定会话详情")
    p_pre.add_argument("session_id", help="会话 ID")

    # hook 子命令（TaskComplete 自动异步摘要）
    p_hook = sub.add_parser("hook", help="管理 Cline TaskComplete Hook（任务结束自动异步生成摘要缓存）")
    hook_sub = p_hook.add_subparsers(dest="hook_cmd")

    p_hi = hook_sub.add_parser("install", help="安装 TaskComplete Hook（默认全局 ~/Documents/Cline/Hooks）")
    p_hi.add_argument("--workspace", "-w", action="store_true", help="安装到当前工作区 .clinerules/hooks/")
    p_hi.add_argument("--dir", default="", help="自定义 Hook 安装目录")
    p_hi.add_argument("--model", "-m", default="", help="可选：指定总结模型（透传给 cline -m）")
    p_hi.add_argument("--heuristic-only", action="store_true", help="仅用本地启发式摘要，不调用 LLM")
    p_hi.add_argument("--force", "-f", action="store_true", help="强制覆盖已有 Hook 文件")

    p_hu = hook_sub.add_parser("uninstall", help="卸载由 csf 安装的 TaskComplete Hook")
    p_hu.add_argument("--workspace", "-w", action="store_true", help="卸载当前工作区 .clinerules/hooks/ 下的 Hook")
    p_hu.add_argument("--dir", default="", help="自定义 Hook 目录")
    p_hu.add_argument("--force", "-f", action="store_true", help="强制删除非 csf 标记的 Hook")

    hook_sub.add_parser("status", help="查看 Hook 安装状态与最近后台运行日志")

    p_hr = hook_sub.add_parser("run", help="供 Cline TaskComplete Hook 调用的入口（从 stdin 读 JSON 并异步派发）")
    p_hr.add_argument("--model", "-m", default="", help="可选：指定总结模型")
    p_hr.add_argument("--heuristic-only", action="store_true", help="仅用启发式摘要")
    p_hr.add_argument("--delay", type=float, default=1.0, help="后台延迟等待落盘秒数（默认 1.0）")
    p_hr.add_argument("--sync", action="store_true", help="同步执行（仅供调试/测试）")

    p_hw = hook_sub.add_parser("worker", help="后台异步摘要 Worker（由 hook run 自动拉起）")
    p_hw.add_argument("--session-id", default="", help="会话 ID")
    p_hw.add_argument("--cwd", default="", help="工作目录")
    p_hw.add_argument("--model", "-m", default="", help="可选：指定总结模型")
    p_hw.add_argument("--heuristic-only", action="store_true", help="仅用启发式摘要")
    p_hw.add_argument("--delay", type=float, default=1.0, help="等待落盘秒数")

    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    known_cmds = {"find", "dirs", "summarize", "rename", "preview", "hook", "-h", "--help"}
    if not argv:
        argv = ["find"]
    elif argv[0] == ".":
        argv = ["find", "--here"] + argv[1:]
    elif argv[0] not in known_cmds:
        argv = ["find"] + argv

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "summarize":
        cmd_summarize(args)
        return
    if args.cmd == "rename":
        cmd_rename(args)
        return
    if args.cmd == "preview":
        cmd_preview(args)
        return
    if args.cmd == "hook":
        hcmd = getattr(args, "hook_cmd", None)
        if hcmd == "install":
            cmd_hook_install(args)
        elif hcmd == "uninstall":
            cmd_hook_uninstall(args)
        elif hcmd == "status":
            cmd_hook_status(args)
        elif hcmd == "run":
            cmd_hook_run(args)
        elif hcmd == "worker":
            cmd_hook_worker(args)
        else:
            parser.parse_args(["hook", "--help"])
        return

    if args.cmd == "dirs":
        tui = K9sTUI(include_all=args.all, start_view="dirs", print_only=args.print_cmd)
        chosen = tui.run()
        if chosen:
            resume_session(chosen, print_only=args.print_cmd)
        return

    # find / 默认 TUI
    if args.list or not sys.stdin.isatty() or not sys.stdout.isatty():
        sessions = load_sessions(include_all=args.all)
        filtered = filter_sessions(sessions, keyword=args.keyword, here=args.here, deep=args.deep)
        for s in filtered:
            dt = str(s.get("updatedAt", ""))[:16].replace("T", " ")
            st = "●" if s.get("status") == "idle" else " "
            print(f"{st} {dt} | {s['id']} | {shorten_path(s.get('cwd', ''))} | {display_title(s)}")
        return

    tui = K9sTUI(
        initial_keyword="" if args.deep else args.keyword,
        here=args.here,
        include_all=args.all,
        start_view="sessions",
        print_only=args.print_cmd,
    )
    if args.deep and args.keyword:
        tui.deep_query = args.keyword
        tui.apply_filters()
    chosen = tui.run()
    if chosen:
        resume_session(chosen, print_only=args.print_cmd)


if __name__ == "__main__":
    main()
