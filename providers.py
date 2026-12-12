"""Readers for the other coding agents ClaudeDash shows: OpenAI Codex and Google Antigravity.

Each find_*() lists the local files as path -> change key, and each parse_*() turns one file into the record
server.parse_file() makes for Claude Code, so server.Index treats them alike. The *_limits() functions ask the
tool's own CLI for the plan limits; no login token is read here. Standard library only, no import of server.py.
"""
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

CODEX = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
GEMINI = Path.home() / ".gemini"
AGY_DIRS = [GEMINI / d for d in ("antigravity", "antigravity-ide", "antigravity-cli")]
CLI_TIMEOUT = 45


def blank():
    """An empty parsed file."""
    return {
        "session": None, "cwd": None, "title": None, "prompt": None, "branch": None,
        "entry": None, "first": None, "last": None, "turns": 0, "errors": 0,
        "sub": False, "msgs": [], "tools": Counter(), "skills": Counter(),
        "mcp": Counter(), "agents": Counter(), "apiErrors": [], "compactions": [], "costs": {},
        "turnTs": [], "errTs": [], "toolIds": {},   # when each prompt was typed; (time, tool) of each failed tool call
    }


def iter_json(path, tail_bytes=0):
    with open(path, "rb") as fh:
        if tail_bytes:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - tail_bytes))
            if size > tail_bytes:
                fh.readline()  # drop the partial first line
        for raw in fh:
            try:
                yield json.loads(raw)
            except ValueError:
                continue


def norm_model(m):
    return (m or "").split("/")[-1].replace(".", "-")


def touch(s, ts):
    """Widen the record's first / last time to ts."""
    s["first"], s["last"] = min(s["first"] or ts, ts), max(s["last"] or ts, ts)


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def stat_key(p):
    """(mtime, size), or None for a file that is gone."""
    try:
        st = p.stat()
    except OSError:
        return None
    return st.st_mtime, st.st_size


def listing(paths):
    return {p: key for p in paths if (key := stat_key(p))}


def drive(path):
    """d:\\x and D:\\x are one folder: show it with the capital letter."""
    return path[:1].upper() + path[1:] if path[1:2] == ":" else path


# ---------------------------------------------------------------- Codex

def find_codex():
    return listing(p for d in ("sessions", "archived_sessions") for p in (CODEX / d).glob("**/*.jsonl"))


def codex_title(sid):
    title = None   # a renamed session is appended again: the last line wins
    try:
        for d in iter_json(CODEX / "session_index.jsonl"):
            if d.get("id") == sid:
                title = d.get("thread_name") or title
    except OSError:
        pass
    return title


def parse_codex(path):
    s, model, effort = blank(), "?", None
    for d in iter_json(path):
        t, p, ts = d.get("type"), d.get("payload") or {}, d.get("timestamp")
        if ts:
            touch(s, ts)
        if t == "session_meta" and not s["session"]:
            s.update(session=p.get("id"), cwd=drive(p.get("cwd") or ""), entry=p.get("originator"),
                     branch=(p.get("git") or {}).get("branch"), sub="subagent" in str(p.get("source")))
        elif t == "turn_context":
            model, effort = norm_model(p.get("model")) or model, p.get("effort")
        elif t == "token_usage_record":   # one per response; input includes the cached part, output the reasoning
            u = p.get("usage") or {}
            r, w = u.get("cached_input_tokens", 0), u.get("cache_write_input_tokens", 0)
            s["msgs"].append((p.get("response_id"), ts, model, u.get("input_tokens", 0) - r - w,
                              u.get("output_tokens", 0), w, 0, r, u.get("reasoning_output_tokens", 0), effort))
        elif t == "event_msg" and p.get("type") == "token_count" and p.get("rate_limits"):
            s["limits"] = {"plan": p["rate_limits"].get("plan_type"), "windows": codex_windows([p["rate_limits"]]), "at": ts}
        elif t == "event_msg" and p.get("type") == "item_completed":
            item = p.get("item") or {}
            if item.get("type") == "UserMessage":
                s["turns"] += 1
                s["turnTs"].append(ts)
                if not s["prompt"]:
                    text = " ".join(c.get("text") or "" for c in item.get("content") or [])
                    s["prompt"] = html.unescape(text).strip()[:200]
            elif item.get("type") in ("FileChange", "WebSearch", "McpToolCall"):
                s["tools"][item["type"]] += 1
        elif t == "response_item" and p.get("type") in ("function_call", "custom_tool_call"):
            s["tools"][p.get("name") or "?"] += 1
    s["title"] = codex_title(s["session"])
    return s


def codex_windows(limits):
    """The windows of rate-limit snapshots, from the app-server (camelCase) or the session logs (snake_case)."""
    out = []
    for lim in limits:
        for k in ("primary", "secondary"):
            w = lim.get(k)
            if not w:
                continue
            minutes, reset = w.get("windowDurationMins", w.get("window_minutes")), w.get("resetsAt", w.get("resets_at"))
            name = lim.get("limitName", lim.get("limit_name"))
            out.append({"kind": f"{lim.get('limitId', lim.get('limit_id'))}:{k}", "name": name, "minutes": minutes,
                        "pct": w.get("usedPercent", w.get("used_percent")), "resetsAt": reset and iso(reset)})
    return out


def cli(name):
    exe = shutil.which(name)
    if not exe:
        raise OSError(f"دستور {name} پیدا نشد")
    return exe


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def codex_limits():
    """The limits as `codex app-server` reports them: the Codex CLI asks with its own login, no model is called."""
    p = subprocess.Popen([cli("codex"), "-s", "read-only", "-a", "never", "app-server"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    timer = threading.Timer(CLI_TIMEOUT, p.kill)
    timer.start()
    try:
        def send(**d):
            p.stdin.write(json.dumps(d).encode() + b"\n")
            p.stdin.flush()
        send(id=0, method="initialize", params={"clientInfo": {"name": "claudedash", "title": "ClaudeDash", "version": "1"}})
        for line in p.stdout:
            d = json.loads(line)
            if d.get("id") == 0:
                send(method="initialized", params={})
                send(id=1, method="account/rateLimits/read")
            elif d.get("id") == 1:
                if "error" in d:
                    raise ValueError(d["error"].get("message"))
                r = d["result"]
                limits = list((r.get("rateLimitsByLimitId") or {}).values()) or [r["rateLimits"]]
                return {"plan": r["rateLimits"].get("planType"), "windows": codex_windows(limits)}
        raise ValueError("codex پاسخی نداد")
    finally:
        timer.cancel()
        p.kill()
        p.wait()


# ---------------------------------------------------------------- Antigravity

def find_antigravity():
    """One file per conversation: the app and the IDE can both hold a copy of it, the newest one is read."""
    best = {}
    for p, key in listing(p for d in AGY_DIRS for p in (d / "conversations").glob("*.db")).items():
        key += stat_key(Path(f"{p}-wal")) or (0, 0)   # new steps wait there until SQLite merges them into the .db
        if p.stem not in best or key > best[p.stem][1]:
            best[p.stem] = (p, key)
    return dict(best.values())


def query(path, sql, *args):
    """Rows of a read-only query. Without a pending -wal the file is opened as immutable, so SQLite leaves no
    -wal / -shm files next to Antigravity's own."""
    wal = Path(f"{path}-wal")
    flag = "mode=ro" if wal.exists() and wal.stat().st_size else "immutable=1"
    db = sqlite3.connect(f"{Path(path).as_uri()}?{flag}", uri=True)
    try:
        return db.execute(sql, args).fetchall()
    finally:
        db.close()


def varint(b, i):
    r = s = 0
    while True:
        x = b[i]
        i += 1
        r |= (x & 127) << s
        s += 7
        if x < 128:
            return r, i


def message(b):
    """Fields of one protobuf message, number -> last value (int, or bytes for strings and sub-messages)."""
    i, out = 0, {}
    while i < len(b):
        key, i = varint(b, i)
        wire = key & 7
        if wire == 0:
            v, i = varint(b, i)
        else:
            n, i = varint(b, i) if wire == 2 else ({1: 8, 5: 4}[wire], i)
            v, i = b[i:i + n], i + n
        out[key >> 3] = v
    return out


def agy_summary(cid):
    """(title, first prompt, folder) of a conversation, from the app's list or the CLI's."""
    title = prompt = folder = None
    for d in AGY_DIRS:
        f = d / "conversation_summaries.db"
        if not f.exists():
            continue
        for t, p, uris in query(f, "select title, preview, workspace_uris from conversation_summaries where conversation_id = ?", cid):
            title, prompt = title or t, prompt or p
            uri = next(iter(json.loads(uris or "[]")), "")
            folder = folder or drive(re.sub(r"^file:///(?=\w:)|^file://", "", unquote(uri)))
    return title, prompt, folder


AGY_PROMPT = 14   # steps.step_type of a message the user typed


def parse_antigravity(path):
    """A conversation's model calls. The files have no published format; the field numbers below were worked out
    from real ones and checked against the totals Antigravity keeps per generation. None when nothing was said."""
    steps = query(path, "select step_type, metadata from steps order by idx")
    if not steps:
        return None
    labels = {}   # model number -> its name, e.g. "Gemini 3.8 Flash (High)"
    for (data,) in query(path, "select data from gen_metadata"):
        gen = message(message(data).get(1, b""))
        model = message(gen.get(4, b"")).get(1)
        if model and 21 in gen:
            labels[model] = gen[21].decode("utf-8", "replace")
    s = blank()
    s["session"], s["entry"] = path.stem, path.parent.parent.name
    s["title"], s["prompt"], s["cwd"] = agy_summary(path.stem)
    for kind, meta in steps:
        m = message(meta or b"")
        created = message(m.get(1, b"")).get(1)
        if not created:
            continue
        ts = iso(created)
        touch(s, ts)
        if kind == AGY_PROMPT:
            s["turns"] += 1
            s["turnTs"].append(ts)
        u = message(m.get(9, b""))   # 1 model, 2 input, 3 output, 4 cache write, 5 cache read, 9 thinking, 11 response id
        if 11 in u:
            name, effort = re.fullmatch(r"(.*?)(?: \((.*)\))?", labels.get(u.get(1), f"model {u.get(1)}")).groups()
            model = re.sub(r"[ .]+", "-", name.lower())
            s["msgs"].append((u[11].decode("utf-8", "replace"), ts, model, u.get(2, 0), u.get(3, 0), u.get(4, 0), 0,
                              u.get(5, 0), u.get(9, 0), effort))
    return s


class NoUsageCommand(ValueError):
    """This agy does not know /usage: it would send it to a model as a prompt, so it must not be asked again."""


AGY_MINUTES = {"weekly": 10080, "5h": 300, "five_hour": 300}


def agy_limits():
    """The limits as `agy -p /usage` reports them: answered by the CLI itself with its own login, no model is called."""
    exe = cli("agy")
    run = lambda *a: subprocess.run([exe, *a], stdin=subprocess.DEVNULL, capture_output=True, timeout=CLI_TIMEOUT,
                                    creationflags=NO_WINDOW).stdout.decode("utf-8", "replace")
    ver = re.search(r"(\d+)\.(\d+)\.(\d+)", run("--version"))
    if not ver or tuple(map(int, ver.groups())) < (1, 1, 11):   # the first release with /usage in print mode
        raise NoUsageCommand("این نسخه agy دستور /usage ندارد؛ با agy update آن را به‌روز کنید")
    j = json.loads(run("-p", "/usage", "--output-format", "json"))
    if (j.get("command") or {}).get("name") != "usage":
        raise NoUsageCommand("agy دستور /usage را نشناخت")
    groups = (j["command"].get("data") or {}).get("groups")
    if not groups:
        raise ValueError("agy لیمیتی برنگرداند (شبکه یا ورود به حساب)")
    return {"windows": [
        {"kind": b.get("id"), "name": g.get("name"), "minutes": AGY_MINUTES.get(b.get("window")),
         "pct": round(100 * (1 - b["remaining_fraction"]), 1), "resetsAt": b.get("reset_time")}
        for g in groups for b in g.get("buckets") or [] if b.get("remaining_fraction") is not None]}
