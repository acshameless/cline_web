#!/usr/bin/env python3
"""
csf (Cline Session Finder) - 替代原生 `cline history` 的跨平台轻量 CLI 工具

核心解决三个痛点：
1. 原生标题误导 -> 调用 `cline` CLI 自身 LLM 生成真实中文摘要与标签并本地缓存（未总结前自动提取对话首尾+涉及文件作为智能预览）
2. 分不清相似 session -> 交互式列表 + 实时预览面板（显示真实摘要、标签、修改过的文件、首尾真实对话）
3. 记不住打开路径 -> 强展示工作目录 cwd、支持 `csf .`（当前目录）与 `csf dirs`（按目录浏览），选中后自动 cd 到对应目录并执行 `cline --id <id>`

数据安全：对 ~/.cline 与 ~/.cline-sr 严格只读（零删除保护），摘要缓存独立保存在 ~/.cline-session-finder/summaries.json。
"""
import argparse
import json
import os
import platform
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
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
SUMMARIZE_TMP_MARKER = "csf-summarize-tmp"

_USER_INPUT_RE = re.compile(r'^\s*<user_input(?:\s+mode="([^"]*)")?\s*>([\s\S]*?)</user_input>\s*$')
_THINKING_RE = re.compile(r"<thinking>[\s\S]*?</thinking>", re.IGNORECASE)


# ==========================================
# 1. 摘要缓存读写（独立存储，绝不碰 .cline*）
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
    """聚合所有 CLI 会话并按 sessionId 去重，自动合并本地摘要缓存"""
    by_id = {}
    is_win = os.name == "nt"

    # 1) 扫描 ~/.cline / ~/.cline-sr 等目录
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

    # 2) 调用 `cline history --json` 合并运行时元数据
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

    # 3) 合并本地摘要缓存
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
        sessions.append(s)

    sessions.sort(key=lambda x: str(x.get("updatedAt", "")), reverse=True)
    return sessions


# ==========================================
# 3. 对话精华提取（供预览 & 供 cline LLM 总结）
# ==========================================

def extract_session_digest(messages_path, max_user_turns=4, max_chars=2400):
    """从 .messages.json 提取高信噪比精华：用户首尾诉求、最后助手结论、工具触及的文件/命令"""
    info = {
        "userTurns": [],
        "lastAssistant": "",
        "touchedFiles": [],
        "toolsUsed": [],
        "turnCount": 0,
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

        # 收集 tool_use 里的文件路径与工具名
        if isinstance(content, list):
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = str(blk.get("type") or "").lower()
                if btype in ("tool_use", "tool_call", "function_call"):
                    tname = str(blk.get("name") or "")
                    add_tool(tname)
                    inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                    for fk in ("path", "file_path", "filePath", "target_file", "filename"):
                        if fk in inp:
                            add_file(inp[fk])
        if isinstance(m.get("tool_calls"), list):
            for tc in m["tool_calls"]:
                if isinstance(tc, dict):
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    add_tool(str(fn.get("name") or ""))
                    try:
                        args = json.loads(fn.get("arguments") or "{}") if isinstance(fn.get("arguments"), str) else {}
                        for fk in ("path", "file_path", "filePath", "filename"):
                            if fk in args:
                                add_file(args[fk])
                    except Exception:
                        pass

        txt = extract_text_safe(content).strip()
        txt = _THINKING_RE.sub("", txt).strip()
        txt, _ = strip_user_input_tag(txt)
        if not txt:
            continue

        if role == "user":
            info["turnCount"] += 1
            all_user.append(txt[:400])
        elif role == "assistant":
            last_asst = txt[:500]

    # 取首 2 条 + 尾 2 条用户真实指令（去重）
    if len(all_user) <= max_user_turns:
        selected_users = all_user
    else:
        selected_users = all_user[:2] + all_user[-(max_user_turns - 2):]

    info["userTurns"] = selected_users
    info["lastAssistant"] = last_asst
    info["touchedFiles"] = files_seen[:12]
    info["toolsUsed"] = tools_seen[:10]

    # 拼装紧凑文本摘要供 LLM 消费
    parts = []
    if info["touchedFiles"]:
        parts.append("涉及文件: " + ", ".join(info["touchedFiles"]))
    if info["toolsUsed"]:
        parts.append("使用工具: " + ", ".join(info["toolsUsed"]))
    for idx, ut in enumerate(selected_users, 1):
        parts.append(f"用户消息{idx}: {ut}")
    if last_asst:
        parts.append(f"助手最终回复: {last_asst}")
    digest_text = "\n".join(parts)
    info["digestText"] = digest_text[:max_chars]
    return info


def build_heuristic_summary(session, digest=None):
    """零延迟启发式摘要：当尚未用 cline LLM 总结时，避免被误导性原标题欺骗"""
    if digest is None:
        digest = extract_session_digest(session.get("messagesPath", ""))
    turns = digest.get("userTurns") or []
    files = digest.get("touchedFiles") or []
    # 如果第一条只是 "hi" 之类很短的话，优先取后面更有信息量的用户消息
    meaningful = [t.splitlines()[0].strip() for t in turns if len(t.strip()) >= 8]
    base = meaningful[-1] if meaningful else (turns[-1].splitlines()[0].strip() if turns else session.get("rawTitle", ""))
    base = re.sub(r"\s+", " ", base)[:68]
    if files:
        file_hint = ", ".join(files[:2])
        if file_hint not in base:
            return f"{base} [{file_hint}]"
    return base or session.get("rawTitle", "")


# ==========================================
# 4. 调用 cline CLI 自身能力生成真实摘要
# ==========================================

def _parse_llm_json_response(raw_output):
    """兼容 cline --json (NDJSON) 与普通纯文本响应，提取 {summary, tags}"""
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

    # 从后往前找包含 "summary" 的 JSON 块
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
    """调用本机 cline CLI 非交互模式，基于对话精华生成精准中文摘要与标签"""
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
        res = subprocess.run(
            cmd,
            cwd=str(tmp_cwd),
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
        digest = extract_session_digest(s.get("messagesPath", ""))
        short_cwd = shorten_path(s.get("cwd", ""))
        print(f"[{idx}/{len(targets)}] {sid} ({short_cwd}) ...", end=" ", flush=True)

        result = None
        if not args.heuristic_only:
            result = summarize_with_cline_cli(
                s, digest, model=args.model or "", cline_cmd=args.cline_cmd or os.environ.get("CSF_CLINE_CMD", "")
            )

        if result:
            summary = result["summary"]
            tags = result["tags"]
            source = result["source"]
            ok_cnt += 1
            print(f"OK -> {summary}")
        else:
            summary = build_heuristic_summary(s, digest)
            tags = digest.get("touchedFiles", [])[:3]
            source = "heuristic"
            print(f"降级启发式 -> {summary}")

        cache[sid] = {
            "mtime": s.get("mtime", 0.0),
            "summary": summary,
            "tags": tags,
            "touched_files": digest.get("touchedFiles", []),
            "cwd": s.get("cwd", ""),
            "source": source,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        save_summary_cache(cache)

    print(f"\n完成！LLM 精准总结 {ok_cnt}/{len(targets)} 条，缓存已保存至 {SUMMARY_CACHE_PATH}")


# ==========================================
# 5. 路径辅助、恢复命令与交互式检索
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


def display_title(s):
    if s.get("summary"):
        tag_str = (" [" + ",".join(s["tags"][:3]) + "]") if s.get("tags") else ""
        return f"{s['summary']}{tag_str}"
    return f"[待总结] {s.get('rawTitle', '')}"


def print_preview(session):
    digest = extract_session_digest(session.get("messagesPath", ""))
    print("=" * 72)
    print(f"Session ID : {session['id']}")
    print(f"工作目录   : {session.get('cwd') or '(未记录)'}")
    print(f"状态 / 模型: {session.get('status') or '-'}  |  {session.get('model') or '-'}  |  {str(session.get('updatedAt', ''))[:16].replace('T', ' ')}")
    if session.get("summary"):
        print(f"真实摘要   : {session['summary']}  ({session.get('summarySource') or 'cached'})")
    else:
        print(f"智能预览   : {build_heuristic_summary(session, digest)}")
    print(f"原始标题   : {session.get('rawTitle') or '-'}")
    if session.get("tags"):
        print(f"标签       : {', '.join(session['tags'])}")
    files = session.get("touchedFiles") or digest.get("touchedFiles") or []
    if files:
        print(f"涉及文件   : {', '.join(files[:8])}")
    print(f"恢复命令   : {build_resume_command(session['id'], session.get('cwd', ''))}")
    print("-" * 72)
    turns = digest.get("userTurns") or []
    if turns:
        print("关键用户消息:")
        for idx, t in enumerate(turns, 1):
            one_line = re.sub(r"\s+", " ", t).strip()[:180]
            print(f"  {idx}. {one_line}")
    if digest.get("lastAssistant"):
        one_asst = re.sub(r"\s+", " ", digest["lastAssistant"]).strip()[:220]
        print(f"\n最后回复:\n  {one_asst}")
    print("=" * 72)


def filter_sessions(sessions, keyword="", here=False, cwd_filter="", deep=False):
    cur_dir = os.getcwd()
    kw = (keyword or "").strip().lower()
    out = []
    for s in sessions:
        if here and not _is_under_cwd(s.get("cwd", ""), cur_dir):
            continue
        if cwd_filter and _norm_path(s.get("cwd", "")) != _norm_path(cwd_filter):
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


def interactive_pick(sessions, use_fzf=True, print_only=False):
    if not sessions:
        print("未找到匹配的 Cline CLI 会话（提示：可加 --all 包含测试/非交互会话，或运行 csf summarize 生成真实摘要）。")
        return

    selected = None
    if use_fzf and shutil.which("fzf"):
        script_path = os.path.abspath(__file__)
        py_exe = shlex.quote(sys.executable) if os.name != "nt" else f'"{sys.executable}"'
        sc_arg = shlex.quote(script_path) if os.name != "nt" else f'"{script_path}"'
        preview_cmd = f"{py_exe} {sc_arg} preview {{1}}"

        lines = []
        for s in sessions:
            dt = str(s.get("updatedAt", ""))[:16].replace("T", " ")
            st = "●" if s.get("status") == "idle" else " "
            cwd_s = shorten_path(s.get("cwd", ""))
            title_s = display_title(s).replace("\t", " ").replace("\n", " ")
            lines.append(f"{s['id']}\t{st} {dt}\t{cwd_s}\t{title_s}")

        proc = subprocess.run(
            [
                "fzf",
                "--delimiter=\t",
                "--with-nth=2,3,4",
                "--preview", preview_cmd,
                "--preview-window=down:45%:wrap",
                "--header=Cline Session Finder | 输入摘要/目录/标签过滤 | 回车自动 cd 并恢复会话",
                "--height=90%",
                "--layout=reverse",
                "--border",
            ],
            input="\n".join(lines),
            text=True,
            capture_output=True,
            encoding="utf-8",
        )
        if proc.returncode == 0 and proc.stdout.strip():
            sel_id = proc.stdout.strip().split("\t")[0]
            selected = next((s for s in sessions if s["id"] == sel_id), None)
    else:
        current = sessions
        while True:
            print(f"\n共 {len(current)} 条会话（输入序号回车直接 cd+恢复 | 输入 p<序号> 预览 | 输入 /关键词 过滤 | q 退出）:")
            print("-" * 96)
            for i, s in enumerate(current[:40]):
                dt = str(s.get("updatedAt", ""))[:16].replace("T", " ")
                st = "●" if s.get("status") == "idle" else " "
                cwd_s = shorten_path(s.get("cwd", ""))
                if len(cwd_s) > 28:
                    cwd_s = "..." + cwd_s[-25:]
                title_s = display_title(s)[:56]
                print(f"[{i:>2}] {st} {dt} | {cwd_s:<28} | {title_s}")
            if len(current) > 40:
                print(f"... 还有 {len(current) - 40} 条，请输入 /关键词 缩小范围")
            print("-" * 96)
            ans = input("选择 [序号 / p序号 / /关键词 / q]: ").strip()
            if not ans or ans.lower() == "q":
                return
            if ans.startswith("/"):
                kw = ans[1:].strip()
                current = filter_sessions(sessions, keyword=kw)
                continue
            if ans.lower().startswith("p") and ans[1:].strip().isdigit():
                idx = int(ans[1:].strip())
                if 0 <= idx < len(current):
                    print_preview(current[idx])
                continue
            if ans.isdigit():
                idx = int(ans)
                if 0 <= idx < len(current):
                    selected = current[idx]
                    break
            print("无效输入，请重新输入。")

    if selected:
        resume_session(selected, print_only=print_only)


def cmd_dirs(args):
    sessions = load_sessions(include_all=args.all)
    groups = {}
    for s in sessions:
        c = s.get("cwd") or "(未记录目录)"
        groups.setdefault(c, []).append(s)

    sorted_dirs = sorted(groups.items(), key=lambda kv: str(kv[1][0].get("updatedAt", "")), reverse=True)
    if not sorted_dirs:
        print("未找到任何会话目录。")
        return

    print("\n按工作目录分组（最新活跃优先）:")
    print("-" * 90)
    for i, (cwd, items) in enumerate(sorted_dirs):
        latest = str(items[0].get("updatedAt", ""))[:16].replace("T", " ")
        sample = display_title(items[0])[:42]
        print(f"[{i:>2}] ({len(items):>2} 条) {latest} | {shorten_path(cwd):<32} | {sample}")
    print("-" * 90)
    ans = input("输入目录序号进入该目录会话列表 (q 退出): ").strip()
    if ans.isdigit() and 0 <= int(ans) < len(sorted_dirs):
        chosen_cwd, items = sorted_dirs[int(ans)]
        print(f"\n已选目录: {chosen_cwd}")
        interactive_pick(items, use_fzf=not args.no_fzf, print_only=args.print_cmd)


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
    print_preview(target)


# ==========================================
# 6. CLI 入口
# ==========================================

def build_parser():
    parser = argparse.ArgumentParser(
        prog="csf",
        description="Cline Session Finder - 替代原生 cline history：LLM 真实摘要 + 按目录浏览 + 自动 cd 恢复会话",
    )
    sub = parser.add_subparsers(dest="cmd")

    # find / pick
    p_find = sub.add_parser("find", help="搜索并交互选择会话（默认命令，可省略 find 直接 csf [关键词]）")
    p_find.add_argument("keyword", nargs="?", default="", help="搜索关键词（匹配摘要/标签/目录/涉及文件/ID）")
    p_find.add_argument("--here", "-.", action="store_true", help="仅显示当前目录及子目录下的会话")
    p_find.add_argument("--deep", "-d", action="store_true", help="同时全文搜索对话正文")
    p_find.add_argument("--list", "-l", action="store_true", help="仅打印列表不进入交互恢复")
    p_find.add_argument("--all", "-a", action="store_true", help="包含非交互测试会话与 Subagent")
    p_find.add_argument("--no-fzf", action="store_true", help="禁用 fzf，使用内置交互菜单")
    p_find.add_argument("--print-cmd", action="store_true", help="选中后仅打印恢复命令，不直接启动 cline")

    # dirs
    p_dirs = sub.add_parser("dirs", help="按工作目录分组浏览会话，解决记不住打开路径的问题")
    p_dirs.add_argument("--all", "-a", action="store_true", help="包含非交互测试会话与 Subagent")
    p_dirs.add_argument("--no-fzf", action="store_true", help="禁用 fzf")
    p_dirs.add_argument("--print-cmd", action="store_true", help="选中后仅打印恢复命令")

    # summarize
    p_sum = sub.add_parser("summarize", help="调用本机 cline CLI 自动为未总结的历史会话生成真实中文摘要与标签")
    p_sum.add_argument("--limit", "-n", type=int, default=15, help="本次最多总结条数（默认 15，0 表示全部）")
    p_sum.add_argument("--force", "-f", action="store_true", help="忽略已有缓存，强制重新总结")
    p_sum.add_argument("--here", "-.", action="store_true", help="仅总结当前目录下的会话")
    p_sum.add_argument("--model", "-m", default="", help="可选：指定用于总结的快速模型（透传给 cline -m）")
    p_sum.add_argument("--cline-cmd", default="", help="可选：自定义非交互 cline 调用前缀（也支持 CSF_CLINE_CMD）")
    p_sum.add_argument("--heuristic-only", action="store_true", help="不调用 LLM，仅用本地启发式快速填充摘要缓存")
    p_sum.add_argument("--all", "-a", action="store_true", help="包含测试会话")

    # rename
    p_ren = sub.add_parser("rename", help="手动给指定会话设置真实摘要与标签")
    p_ren.add_argument("session_id", help="会话 ID")
    p_ren.add_argument("summary", help="自定义摘要")
    p_ren.add_argument("--tags", "-t", default="", help="标签（逗号分隔）")

    # preview
    p_pre = sub.add_parser("preview", help="预览指定会话详情（亦供 fzf 实时预览调用）")
    p_pre.add_argument("session_id", help="会话 ID")

    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)

    # 快捷语法糖：`csf` / `csf .` / `csf 关键词` 自动映射为 `csf find ...`
    known_cmds = {"find", "dirs", "summarize", "rename", "preview", "-h", "--help"}
    if not argv:
        argv = ["find"]
    elif argv[0] == ".":
        argv = ["find", "--here"] + argv[1:]
    elif argv[0] not in known_cmds:
        argv = ["find"] + argv

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "dirs":
        cmd_dirs(args)
    elif args.cmd == "summarize":
        cmd_summarize(args)
    elif args.cmd == "rename":
        cmd_rename(args)
    elif args.cmd == "preview":
        cmd_preview(args)
    else:
        sessions = load_sessions(include_all=args.all)
        filtered = filter_sessions(sessions, keyword=args.keyword, here=args.here, deep=args.deep)
        if args.list:
            for s in filtered:
                dt = str(s.get("updatedAt", ""))[:16].replace("T", " ")
                st = "●" if s.get("status") == "idle" else " "
                print(f"{st} {dt} | {s['id']} | {shorten_path(s.get('cwd', ''))} | {display_title(s)}")
        else:
            interactive_pick(filtered, use_fzf=not args.no_fzf, print_only=args.print_cmd)


if __name__ == "__main__":
    main()
