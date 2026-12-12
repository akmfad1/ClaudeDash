#!/usr/bin/env python3
"""AI Code Dash Telegram bot: dashboard reports, start/continue Claude Code runs, approve tools.

    python bot.py            (settings in bot.json next to this file; see bot.example.json)

Only the private chat named by chat_id in bot.json is served. Runs use `claude -p` with the stream-json SDK protocol,
so every permission prompt of a run arrives here and is answered with Telegram buttons.
Stdlib only; reuses the dashboard's parsing from server.py.
"""
import atexit
import ctypes
import hashlib
import hmac
import itertools
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl

import server as dash

CFG = dash.read_json(dash.HERE / "bot.json")
TOKEN = CFG.get("token")
# Private chats only (group ids are negative): in a group every member could run Claude Code and read the reports.
CHAT = max(int(CFG.get("chat_id") or 0), 0)
IDLE_CLOSE = 30 * 60      # close a finished run's process after this long without a message
ASK_TIMEOUT = 15 * 60     # unanswered permission prompts are denied after this long (hook: left to the app)
AWAY_AFTER = float(CFG.get("away_minutes", 3)) * 60   # hooks use Telegram only after this long without keyboard/mouse
DENY = {"behavior": "deny", "message": "The user denied this from Telegram."}
NO_CLAUDE = 'Claude Code پیدا نشد؛ مسیر کامل آن را در کلید "claude" فایل bot.json بنویسید.'
# Dashboard as a Telegram mini app: frpc (next to this file) tunnels it to https://<name>.<domain>/ on an frps server
TUNNEL = CFG.get("tunnel") or {}
DASH_URL = f"https://{TUNNEL['name']}.{TUNNEL['domain']}/" if TUNNEL.get("name") and TUNNEL.get("domain") else None
INIT_MAX_AGE = 24 * 3600   # a mini app left open longer has to be opened again from the bot

FA = str.maketrans("0123456789.", "۰۱۲۳۴۵۶۷۸۹٫")
WEEKDAYS = ["دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه"]
LIMIT_NAMES = {"session": "۵ ساعته", "weekly_all": "هفتگی", "weekly_opus": "هفتگی Opus", "weekly_sonnet": "هفتگی Sonnet"}

state = {"run": None, "sessions": [], "projects": [], "own": set(),  # own: sessions the bot ran
         "alerts": dash.read_local().get("alerts", True),   # unprompted reports (on while away)
         "target": None,   # ("new", cwd) or ("sid", session id): where the next plain message goes
         "draft": None,    # a task typed before a project was chosen
         "held": None,     # (session id, text) waiting for "run it separately" on a session open idle in the app
         "last": None}     # the bot's last session, continued by a plain message when nothing else is open
msg_session = {}          # telegram message_id -> Claude session id (reply to continue it)
pending = {}              # key -> open permission prompt
inbox = {}                # app session id -> Telegram messages its Stop hook hands over
inbox_cv = threading.Condition()
listening = set()         # app sessions whose Stop hook is waiting for a Telegram message
relayed = set()           # app sessions working on a Telegram message: their next reply goes to Telegram
keys = itertools.count(1)


def log(s):
    print(datetime.now().strftime("%m-%d %H:%M:%S"), s, flush=True)


# ---------------------------------------------------------------- telegram

def tg(method, **params):
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}", data=json.dumps(params).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=params.get("timeout", 0) + 20) as r:
            return json.loads(r.read()).get("result")
    except urllib.error.HTTPError as e:
        log(f"telegram {method}: {e.code} {e.read()[:200]!r}")
    except (OSError, ValueError) as e:
        log(f"telegram {method}: {e}")
    return None


def send(text, session=None, **kw):
    """Send (in 4000-char pieces); remember which session the message belongs to."""
    mid = None
    for i in range(0, max(len(text), 1), 4000):
        m = tg("sendMessage", chat_id=CHAT, text=text[i:i + 4000], disable_web_page_preview=True, **kw)
        mid = m and m["message_id"] or mid
    if mid and session:
        msg_session[mid] = session
    return mid


def kb(rows):
    """Inline buttons from rows of (text, callback_data); {} when there are none."""
    return {"reply_markup": {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in r] for r in rows]}} if rows else {}


# ---------------------------------------------------------------- mini app

def mini_app_ok(init):
    """initData that Telegram signed for this bot, opened from the bot's own chat in the last day
    (core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app)."""
    fields = dict(parse_qsl(init, keep_blank_values=True))
    got = fields.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not (got and hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), got)):
        return False
    try:
        user, age = json.loads(fields.get("user") or "{}"), time.time() - int(fields.get("auth_date") or 0)
    except ValueError:
        return False
    return bool(CHAT) and user.get("id") == CHAT and age < INIT_MAX_AGE


def start_tunnel():
    """Run frpc so the mini app reaches this dashboard; frpc reconnects by itself and stops with AI Code Dash."""
    exe = Path(TUNNEL.get("frpc") or dash.HERE / "frpc.exe")
    if not (DASH_URL and TUNNEL.get("token")):
        return
    if not exe.exists():
        return log(f"tunnel: {exe} پیدا نشد؛ داشبورد در تلگرام باز نمی‌شود")
    # wss on 443 through the server's HTTPS proxy: no extra port, any network; frps checks user + token per user
    host, _, port = (TUNNEL.get("server") or f"tun.{TUNNEL['domain']}:443").rpartition(":")
    conf = dash.HERE / "frpc.toml"
    conf.write_text("\n".join([
        f"serverAddr = {json.dumps(host)}", f"serverPort = {int(port)}", "loginFailExit = false",
        'transport.protocol = "wss"', f"user = {json.dumps(TUNNEL['name'])}",
        'metadatas.token = "{{ .Envs.FRP_TOKEN }}"',   # the token stays in bot.json only
        f"log.to = {json.dumps((dash.HERE / 'frpc.log').as_posix())}", "log.maxDays = 3", "",
        "[[proxies]]", f"name = {json.dumps(TUNNEL['name'])}", 'type = "http"', 'localIP = "127.0.0.1"',
        f"localPort = {dash.PORT}", f"subdomain = {json.dumps(TUNNEL['name'])}", ""]), "utf-8")
    proc = subprocess.Popen([str(exe), "-c", str(conf)], env=dict(os.environ, FRP_TOKEN=TUNNEL["token"]),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    atexit.register(proc.terminate)
    log(f"tunnel: {DASH_URL}")


# ---------------------------------------------------------------- format

def fa(n, d=0):
    return f"{n:,.{d}f}".replace(",", "٬").translate(FA)


def tok(n):
    return (fa(n / 1e9, 2) + " میلیارد" if n >= 1e9 else fa(n / 1e6, 1) + " میلیون" if n >= 1e6
            else fa(n / 1e3, 1) + " هزار" if n >= 1e3 else fa(n))


def usd(c):
    return fa(c, 2 if c < 10 else 0) + " دلار"


def dur(sec):
    m = max(0, int(sec // 60))
    d, h = m // 1440, m % 1440 // 60
    return f"{fa(d)} روز و {fa(h)} ساعت" if d else f"{fa(h)} ساعت و {fa(m % 60)} دقیقه" if h else f"{fa(m)} دقیقه"


def when(iso):
    dt, now = dash.parse_ts(iso), datetime.now().astimezone()
    if not dt:   # a window that has not started has no reset time
        return "—"
    dt += timedelta(seconds=30)   # to the nearest minute: the API's 19:29:59 and 19:30:00 are one time
    day = {0: "امروز", 1: "فردا"}.get((dt.date() - now.date()).days, WEEKDAYS[dt.weekday()])
    return f"{day} {dt.strftime('%H:%M').translate(FA)} ({dur((dt - now).total_seconds())} دیگر)"


def ago(iso):
    dt = dash.parse_ts(iso or "")
    return dur(time.time() - dt.timestamp()) + " پیش" if dt else "—"


def bar(pct):
    n = round(min(100, pct) / 10)
    return "▰" * n + "▱" * (10 - n)


def proj(path):
    return Path(path).name.strip() or path


def short(s, n=60):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n] + "…"


def describe(tool, inp):
    if tool == "Bash":
        return inp.get("command", "")[:1500]
    if tool == "Write":
        return f"{inp.get('file_path')}\n---\n{inp.get('content', '')[:500]}"
    if tool == "Edit":
        return f"{inp.get('file_path')}\n- {short(inp.get('old_string'), 300)}\n+ {short(inp.get('new_string'), 300)}"
    return json.dumps(inp, ensure_ascii=False)[:800]


# ---------------------------------------------------------------- claude runs

def find_claude():
    """The "claude" key of bot.json, else the newest claude.exe of the native installer and the desktop app,
    else whatever is on PATH (winget, or npm's claude.cmd)."""
    if CFG.get("claude"):
        return CFG["claude"]
    local, roaming = (Path(os.environ.get(k, "")) for k in ("LOCALAPPDATA", "APPDATA"))
    exes = [Path.home() / ".local" / "bin" / "claude.exe",
            *(local / "Claude-3p" / "claude-code").glob("*/*/claude.exe"),
            *(roaming / "Claude" / "claude-code").glob("*/*/claude.exe")]
    exes = [p for p in exes if p.is_file()]
    return str(max(exes, key=lambda p: p.stat().st_mtime)) if exes else shutil.which("claude") or "claude"


class Run:
    """One `claude -p` process kept open for follow-up messages."""

    def __init__(self, cwd, prompt, resume=None):
        args = [find_claude(), "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--permission-prompt-tool", "stdio"]
        args += ["--resume", resume] if resume else []
        args += ["--model", CFG["model"]] if CFG.get("model") else []
        self.proc = subprocess.Popen(args, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.cwd, self.sid, self.busy, self.last, self.announced = cwd, resume, True, time.time(), False
        self.started, self.ntools, self.last_tool = time.time(), 0, ""
        self.tools, self.err, self.lock = [], deque(maxlen=10), threading.Lock()
        self.write({"type": "control_request", "request_id": "init", "request": {"subtype": "initialize", "hooks": None}})
        self.say(prompt)
        threading.Thread(target=self.read, daemon=True).start()
        threading.Thread(target=lambda: self.err.extend(self.proc.stderr), daemon=True).start()

    def write(self, obj):
        try:
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def say(self, text):
        self.busy, self.last, self.started, self.ntools = True, time.time(), time.time(), 0
        return self.write({"type": "user", "message": {"role": "user", "content": text},
                           "parent_tool_use_id": None, "session_id": self.sid or "default"})

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass

    def stop(self):
        self.proc.kill()

    def flush(self):
        with self.lock:
            lines, self.tools = self.tools, []
        if lines:
            more = f"\n… و {fa(len(lines) - 15)} مورد دیگر" if len(lines) > 15 else ""
            send("\n".join(lines[-15:]) + more, self.sid)

    def read(self):
        for line in self.proc.stdout:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            t, sub = d.get("type"), d.get("parent_tool_use_id")
            if t == "system" and d.get("subtype") == "init" and (not self.announced or self.sid != d.get("session_id")):
                verb = "↪️ ادامه" if self.sid == d.get("session_id") else "▶️ شروع"
                self.sid = state["last"] = d.get("session_id")
                self.announced = True
                state["own"].add(self.sid)
                send(f"{verb} در {self.cwd}\nنشست {self.sid[:8]}", self.sid)
            elif t == "assistant" and not sub:
                for c in d["message"].get("content") or []:
                    if c.get("type") == "tool_use":
                        self.ntools += 1
                        self.last_tool = f"{c.get('name')} {short(dash.tool_label(c.get('name'), c.get('input')), 110)}"
                        with self.lock:
                            self.tools.append("⚙ " + self.last_tool)
                    elif c.get("type") == "text" and c.get("text", "").strip():
                        self.flush()
                        send(c["text"], self.sid)
            elif t == "control_request" and d["request"].get("subtype") == "can_use_tool":
                self.flush()
                ask(self, d["request_id"], d["request"])
            elif t == "result":
                self.flush()
                self.busy, self.last = False, time.time()
                ok = d.get("subtype") == "success" and not d.get("is_error")
                send(f"{'✅ تمام شد' if ok else '❌ با خطا تمام شد'} · {fa(d.get('num_turns') or 0)} نوبت · "
                     f"{usd(d.get('total_cost_usd') or 0)} · نشست {str(self.sid)[:8]}\n"
                     "برای ادامه همین‌جا بنویسید یا به پیام‌های این نشست پاسخ دهید.", self.sid)
        self.proc.wait()
        self.flush()
        if self.busy:
            send("⏹ اجرای Claude بسته شد." + ("\n" + "".join(self.err)[-800:] if self.err else ""), self.sid)
        for k in [k for k, p in pending.items() if p["run"] is self]:
            pending.pop(k, None)
        if state["run"] is self:
            state["run"] = None


def ask(run, request_id, r, sid=None, head=""):
    """Show a permission prompt or AskUserQuestion in Telegram: from a bot run, or (run=None) from the hook."""
    key = str(next(keys))
    name, inp, sid = r.get("display_name") or r.get("tool_name"), r.get("input") or {}, sid or run.sid
    p = pending[key] = {"run": run, "req": request_id, "input": inp, "sugg": r.get("permission_suggestions"),
                        "msgs": {}, "t": time.time(), "done": threading.Event(), "out": None, "key": key, "sid": sid}
    if r.get("tool_name") == "AskUserQuestion" and inp.get("questions"):
        p.update(qs=inp["questions"], ans={}, picked={})
        for i, q in enumerate(p["qs"]):
            opts = "\n".join(f"{fa(j)}. {o.get('label')}" + (f" — {o['description']}" if o.get("description") else "")
                             for j, o in enumerate(q.get("options") or [], 1))
            text = (f"❓ {q.get('header') or 'پرسش'}{head}\n{q.get('question')}\n\n{opts}\n\n"
                    + ("چند گزینه را بزنید و بعد «تایید»، " if q.get("multiSelect") else "")
                    + "یا جواب خود را بنویسید.")
            p["msgs"][i] = (send(text, sid, reply_markup=question_kb(key, i)), text)
        return p
    text = f"🔐 اجازه برای {name}{head}\n{describe(r.get('tool_name'), inp)}"
    row = [{"text": "✅ اجازه", "callback_data": f"p:{key}:a"}, {"text": "❌ رد", "callback_data": f"p:{key}:d"}]
    if r.get("permission_suggestions"):
        row.insert(1, {"text": "✅ همیشه در این نشست", "callback_data": f"p:{key}:s"})
    p["msgs"][0] = (send(text, sid, reply_markup={"inline_keyboard": [row]}), text)
    return p


def question_kb(key, i):
    p = pending[key]
    q, picked = p["qs"][i], p["picked"].get(i, set())
    rows = [[{"text": ("☑ " if j in picked else "") + o.get("label", ""), "callback_data": f"q:{key}:{i}:{j}"}]
            for j, o in enumerate(q.get("options") or [])]
    rows.append(([{"text": "✔ تایید", "callback_data": f"q:{key}:{i}:ok"}] if q.get("multiSelect") else [])
                + [{"text": "❌ نپرس", "callback_data": f"p:{key}:d"}])
    return {"inline_keyboard": rows}


def respond(p, resp):
    """Send the decision to the bot run, or hand it to the waiting hook request (None = no decision)."""
    if p["run"]:
        p["run"].write({"type": "control_response",
                        "response": {"subtype": "success", "request_id": p["req"], "response": resp or DENY}})
    else:
        p["out"] = resp and {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": resp}}
    p["done"].set()


def answer(key, choice, note=None):
    """choice: a = allow, s = allow and keep for this session, d = deny, t = timed out (hook: no decision)."""
    p = pending.pop(key, None)
    if not p:
        return False
    if choice in ("a", "s"):
        resp = {"behavior": "allow", "updatedInput": p["input"]}
        if choice == "s":
            resp["updatedPermissions"] = [{**u, "destination": "session"} for u in p["sugg"]]
    else:
        resp = None if choice == "t" else DENY
    respond(p, resp)
    verdict = note or {"a": "✅ اجازه داده شد", "s": "✅ اجازه داده شد (همیشه در این نشست)", "d": "❌ رد شد"}[choice]
    for i, (mid, text) in p["msgs"].items():
        if mid and i not in p.get("ans", {}):
            tg("editMessageText", chat_id=CHAT, message_id=mid, text=text[:3900] + "\n\n" + verdict)
    return True


def choose(key, i, pick=None, typed=None):
    """An option button (pick = index or "ok") or a typed answer for question i of an AskUserQuestion prompt."""
    p = pending.get(key)
    if not p or "qs" not in p or i in p["ans"]:
        return False
    q, picked = p["qs"][i], p["picked"].setdefault(i, set())
    labels = [o.get("label", "") for o in q.get("options") or []]
    if typed is None and q.get("multiSelect") and pick != "ok":
        picked ^= {pick}
        tg("editMessageReplyMarkup", chat_id=CHAT, message_id=p["msgs"][i][0], reply_markup=question_kb(key, i))
        return True
    if typed is None and pick == "ok" and not picked:
        return False
    p["ans"][i] = typed or (", ".join(labels[j] for j in sorted(picked)) if pick == "ok" else labels[pick])
    mid, text = p["msgs"][i]
    tg("editMessageText", chat_id=CHAT, message_id=mid, text=text[:3900] + "\n\n✅ جواب: " + p["ans"][i])
    if len(p["ans"]) == len(p["qs"]):
        pending.pop(key, None)
        answers = {p["qs"][k]["question"]: v for k, v in p["ans"].items()}
        respond(p, {"behavior": "allow", "updatedInput": {**p["input"], "answers": answers}})
    return True


def open_question():
    """(key, index) of the first unanswered AskUserQuestion question, for a typed answer."""
    return next(((k, i) for k, p in pending.items() if "qs" in p for i in range(len(p["qs"])) if i not in p["ans"]), None)


def idle_input():
    """Seconds since the last keyboard or mouse input on this PC (0 when unknown: assume the user is there)."""
    try:
        li = (ctypes.c_uint32 * 2)(8, 0)   # LASTINPUTINFO {cbSize, dwTime}
        if not ctypes.windll.user32.GetLastInputInfo(li):
            return 0
        return ((ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF) - li[1] & 0xFFFFFFFF) / 1000
    except (AttributeError, OSError):
        return 0


def away():
    """Reports are on and nobody has touched the PC for AWAY_AFTER: only then do the hooks wait on Telegram."""
    return bool(CHAT) and state["alerts"] and idle_input() >= AWAY_AFTER


def hook_request(d):
    """PermissionRequest hook of any Claude Code session (POST /api/hook/permission): ask in Telegram while
    the user is away (see away()). None = no decision, so the app asks as usual."""
    sid = d.get("session_id")
    if not away() or sid in state["own"] or d.get("hook_event_name") != "PermissionRequest":
        return None   # the bot's own runs already ask over stdio
    s = dash.INDEX.sessions.get(sid) or {}
    head = f"\n📁 {proj(d.get('cwd') or '')} · {short(s.get('title') or s.get('prompt') or str(sid)[:8], 50)} (برنامه Claude)"
    p = ask(None, None, {"tool_name": d.get("tool_name"), "input": d.get("tool_input"),
                         "permission_suggestions": d.get("permission_suggestions")}, sid, head)
    if not p["done"].wait(ASK_TIMEOUT):
        answer(p["key"], "t", "⌛ بی‌پاسخ ماند؛ در برنامه Claude بپرسید")
    return p["out"]


def back_in_app(path, pos):
    """While a Stop hook waits, the app writes a queue entry when the user types there and hook_cancelled
    when they stop the turn: either way the user is back, so the wait ends."""
    if pos is None:
        return False
    with open(path, "rb") as fh:
        fh.seek(pos)
        return any(b'"type":"queue-operation"' in raw or b'"type":"hook_cancelled"' in raw for raw in fh)


def stop_hook(d):
    """Stop hook of any Claude Code session (POST /api/hook/stop): hand the open session the Telegram messages
    queued for it, and while the user is away wait for one, so it goes on in the app. None = stop as usual."""
    sid, path = d.get("session_id"), d.get("transcript_path")
    # No transcript file: a throwaway run (`claude -p --no-session-persistence` from a script), nobody to wait for.
    if not CHAT or sid in state["own"] or not Path(path or "").is_file():
        return None
    name = f"«{short(title(str(sid), dash.open_sessions()), 60)}» ({proj(d.get('cwd') or '')})"
    was = sid in relayed   # was: this turn answered a Telegram message
    relayed.discard(sid)
    wait = not inbox.get(sid) and away()
    reply = (d.get("last_assistant_message") or next(
        (i["text"] for i in reversed(dash.conversation(path)) if i["k"] == "assistant"), "")
             if was or wait else "")
    with inbox_cv:
        if was and not (wait and not inbox.get(sid)):
            send(f"✅ {name}:\n{reply or 'کار تمام شد.'}", sid)
        if wait and not inbox.get(sid):
            listening.add(sid)
            body = (f"✅ {name}:\n{reply[:3000] or 'کار تمام شد.'}" if was
                    else f"⏸ {name}\n🗨 {short(reply, 600) or 'کار تمام شد.'}")
            mid = send(f"{body}\n\n⏸ منتظر شماست: تا {dur(ASK_TIMEOUT)} به این پیام پاسخ دهید تا همان نشست ادامه دهد."
                       " اگر پشت سیستم برگردید، زودتر تمام می‌شود.", sid)
            end = time.time() + ASK_TIMEOUT
            pos = Path(path).stat().st_size
            while not inbox.get(sid) and away() and time.time() < end and not back_in_app(path, pos):
                inbox_cv.wait(3)
            listening.discard(sid)
            if mid and not inbox.get(sid):   # the waiting line is replaced, so the message does not contradict itself
                why = ("در برنامه Claude ادامه دادید یا متوقفش کردید" if back_in_app(path, pos)
                       else "گزارش‌ها خاموش شد" if not state["alerts"]
                       else f"{dur(ASK_TIMEOUT)} گذشت" if time.time() >= end else "پشت سیستم برگشتید")
                tg("editMessageText", chat_id=CHAT, message_id=mid, text=f"{body}\n\n⏹ دیگر منتظر نیست: {why}.")
            if back_in_app(path, pos):
                return None   # leave Telegram messages queued for the end of the turn the user started there
        texts = inbox.pop(sid, [])
    if not texts:
        return None
    relayed.add(sid)
    return {"decision": "block",
            "reason": "The user sent this from Telegram; treat it as their next message:\n\n" + "\n\n".join(texts)}


def start(cwd, prompt, resume=None):
    old = state["run"]
    if old and old.busy:
        return send("یک اجرا هنوز در جریان است؛ اول /stop یا صبر کنید تا تمام شود.")
    if old:
        old.close()
    if not Path(cwd).is_dir():
        return send(f"پوشه پیدا نشد: {cwd}")
    try:
        state["run"] = Run(cwd, prompt, resume)
    except FileNotFoundError:
        send(NO_CLAUDE)


# ---------------------------------------------------------------- commands

def cmd_help(_=""):
    send("کار با نشست‌ها:\n"
         "• کار تازه: دستور را بنویسید و پروژه را انتخاب کنید (یا اول 📁 پروژه‌ها).\n"
         "• ادامه: 💬 نشست‌ها، یک نشست را بزنید و پیامتان را بنویسید؛ یا به هر پیام آن نشست پاسخ دهید.\n"
         "• پیام ساده به اجرای باز، یا اگر بسته است به آخرین نشست ربات می‌رود.\n"
         "• 📊 وضعیت: کار فعلی، اجازه‌های منتظر و نشست‌های فعال دیگر.\n"
         "• 🔔 گزارش: محدودیت‌ها و ریست؛ و وقتی چند دقیقه با سیستم کار نکنید، اجازه‌ها، پرسش‌ها و پایان کار نشست‌های"
         " برنامه Claude هم این‌جا می‌آید. از آیکون کنار ساعت هم روشن و خاموش می‌شود.\n\n"
         "دستورها: /dash /status /sessions /projects /usage /today /stop /alerts\n"
         "/new <شماره پروژه یا مسیر> <دستور> · /continue <شماره یا شناسه نشست> <پیام>", reply_markup=MAIN_KB)


def cmd_usage(_=""):
    l = dash.limits()
    lines = ["⚠️ " + l["error"]] if l.get("error") else []
    if l.get("stale"):
        lines.append(f"⚠️ {l['stale']}؛ آخرین داده خوانده‌شده ({ago(l['at'])}):")
    for w in l.get("windows", []):
        lines.append(f"{LIMIT_NAMES.get(w['kind'], w['kind'])}: {fa(w['pct'])}٪  {bar(w['pct'])}\n   ریست {when(w['resetsAt'])}")
    s, b = l["signals"], l["block"]
    if b.get("active"):
        lines.append(f"پنجره فعلی (برآورد محلی): {tok(b['total'])} توکن · {usd(b['cost'])}")
    lines.append(f"این هفته: زمینه بالای ۱۵۰ هزار {fa(s['bigCtx'] * 100)}٪ · مدل سنگین {fa(s['heavy'] * 100)}٪ هزینه"
                 f" · زیرعامل {fa(s['sub'] * 100)}٪")
    if s.get("top"):
        lines.append(f"پرمصرف‌ترین نشست: {short(s['top']['title'], 50)} ({fa(s['top']['share'] * 100)}٪)")
    send("\n".join(lines))


def cmd_today(_=""):
    o = dash.overview(dash.window({"days": "30"}))
    send("\n".join(f"{n}: {usd(x['cost'])} · {tok(x['total'])} توکن · {fa(x['calls'])} فراخوانی"
                   for n, x in (("امروز", o["today"]), ("۷ روز", o["week"]), ("۳۰ روز", o["month"]))))


def cmd_sessions(_=""):
    rows = dash.sessions(None, None, 10)["rows"]
    state["sessions"] = [s["id"] for s in rows]
    if not rows:
        return send("نشستی نیست")
    opened = dash.open_sessions()
    send("نشست‌های اخیر (🟢 در کار، ⚪ باز و بی‌کار در برنامه Claude)؛ یکی را بزنید تا وضعیتش را ببینید و ادامه دهید:",
         **kb([[(f"{fa(i)}. {icon(s['id'], opened.get(s['id']))} {short(title(s['id'], opened), 38)} · {proj(s['projectName'])}"
                 f" · {ago(s['last'])}", "c:" + s["id"])] for i, s in enumerate(rows, 1)]))


def title(sid, opened=None):
    """The session's name in the app when it is open there, else its title or first prompt."""
    s = dash.INDEX.sessions.get(sid) or {}
    return ((opened or {}).get(sid) or {}).get("name") or s.get("title") or s.get("prompt") or sid[:8]


def project_list():
    rows = [p for p in dash.projects(dash.window({"days": "90"})) if p["key"] not in ("scratch", "unknown")]
    state["projects"] = [p["name"] for p in rows]
    return state["projects"]


def cmd_projects(_=""):
    names = project_list()
    if not names:
        return send("پروژه‌ای نیست")
    btns = [(f"{fa(i)}. {proj(p)}", f"n:{i}") for i, p in enumerate(names, 1)]
    send("کار تازه در کدام پروژه؟" if state["draft"] else "یک پروژه را بزنید، بعد دستور را بنویسید:",
         **kb([btns[i:i + 2] for i in range(0, len(btns), 2)]))


def alive(run):
    return bool(run) and run.proc.poll() is None


def waiting_on(waits):
    if waits:
        return "❓ منتظر جواب پرسش (پیام بالا)" if any("qs" in p for p in waits) else "🔐 منتظر اجازه شما (پیام بالا)"


def run_state(run):
    w = waiting_on([p for p in pending.values() if p["run"] is run])
    if w:
        return w
    if run.busy:
        return (f"🟢 در حال کار · {dur(time.time() - run.started)} · {fa(run.ntools)} ابزار"
                + (f"\n   آخرین: {short(run.last_tool, 90)}" if run.last_tool else ""))
    return f"⏸ منتظر پیام شما · {dur(time.time() - run.last)}"


def idle_sec(s):
    return time.time() - max((Path(f).stat().st_mtime for f in s["files"] if Path(f).exists()), default=0)


def icon(sid, o):
    """One mark for a session open in the app (o from dash.open_sessions()); "" when it is closed."""
    if sid in listening or any(p["sid"] == sid for p in pending.values()):
        return "⏸" if sid in listening else "🔐"
    return "" if not o else "⚪" if o["status"] == "idle" else "🟢"


def app_state(sid, o):
    """Status line of a session that is not the bot's run: waiting on Telegram, working or idle in the app, or closed."""
    w = waiting_on([p for p in pending.values() if not p["run"] and p["sid"] == sid])
    if w or sid in listening:
        return w or "⏸ در برنامه Claude منتظر پیام تلگرام شماست"
    if not o:
        return None
    since = dur(time.time() - o["since"])
    return (f"⚪ در برنامه Claude باز و بی‌کار · {since}" if o["status"] == "idle"
            else f"🟢 در برنامه Claude در حال کار · {since}؛ پیامتان در پایان این نوبت به آن داده می‌شود")


def session_card(sid):
    s = dash.INDEX.sessions.get(sid)
    if not s:
        return "این نشست پیدا نشد"
    main = [f for f in s["files"] if "subagents" not in Path(f).parts]
    items = dash.conversation(main[0]) if main else []
    run, o = state["run"], dash.open_sessions().get(sid)
    st = (run_state(run) if alive(run) and run.sid == sid
          else app_state(sid, o) or f"⚫ بسته · آخرین فعالیت {dur(idle_sec(s))} پیش")
    tool = next((i for i in reversed(items) if i["k"] == "tool"), None)
    text = next((i for i in reversed(items) if i["k"] == "assistant"), None)
    lines = [f"💬 {short((o or {}).get('name') or s['title'] or s['prompt'] or sid, 70)}",
             f"📁 {proj(s['projectName'])} · {sid[:8]} · {usd(s['cost'])}",
             f"🧠 {'، '.join(m for m, _ in s['models'].most_common(2)) or '—'} · {tok(s['tokens'])} توکن · {fa(s['turns'])} نوبت",
             st]
    if tool:
        lines.append(f"⚙ آخرین ابزار: {short(tool['name'] + ' ' + tool['text'], 100)}")
    if text:
        lines.append(f"🗨 آخرین پاسخ: {short(text['text'], 400)}")
    return "\n".join(lines)


def cmd_status(_=""):
    run, lines, rows = state["run"], [], []
    if alive(run):
        lines.append(f"🤖 اجرای ربات: {proj(run.cwd)} · {run.sid[:8] if run.sid else 'در حال شروع'}\n{run_state(run)}")
        rows.append([("⏹ توقف", "x:")] + ([("ℹ️ جزئیات", "c:" + run.sid)] if run.sid else []))
    else:
        lines.append("🤖 اجرای بازی در ربات نیست")
    t = state["target"]
    if t:
        lines.append("✍️ پیام بعدی: " + (f"کار تازه در {proj(t[1])}" if t[0] == "new" else f"ادامه نشست {t[1][:8]}"))
    elif not alive(run) and state["last"]:
        lines.append(f"✍️ پیام بعدی: ادامه آخرین نشست ربات ({state['last'][:8]})")
    opened = dash.open_sessions()
    act = sorted(((k, o) for k, o in opened.items() if not (alive(run) and k == run.sid)), key=lambda x: -x[1]["since"])[:8]
    if act:
        lines.append("\nنشست‌های باز در برنامه Claude (🟢 در کار، ⚪ بی‌کار، 🔐 منتظر اجازه، ⏸ منتظر پیام؛ بزنید):")
        rows += [[(f"{icon(k, o)} {short(title(k, opened), 36)} · {proj(o['cwd'])} · {dur(time.time() - o['since'])}",
                   "c:" + k)] for k, o in act]
    send("\n".join(lines), **kb(rows))


def on_session(sid):
    state["target"] = ("sid", sid)
    send(session_card(sid) + "\n\n✍️ پیام بعدی شما این نشست را ادامه می‌دهد.", sid,
         **kb([[("🔄 به‌روز کن", "c:" + sid), ("📜 پیام‌های اخیر", f"m:{sid}:0")]]))


def on_history(ref, per=6):
    """The session's recent messages, `per` at a time from the end (page 0 = newest); runs of tools fold into one line."""
    sid, _, page = ref.rpartition(":")
    page, s = int(page or 0), dash.INDEX.sessions.get(sid)
    if not s:
        return send("این نشست پیدا نشد")
    main = [f for f in s["files"] if "subagents" not in Path(f).parts]
    rows = []
    for i in dash.conversation(main[0]) if main else []:
        if i["k"] == "tool":
            if rows and rows[-1][0] == "tool":
                rows[-1][1].append(i["name"])
            else:
                rows.append(("tool", [i["name"]]))
        elif i["k"] in ("user", "assistant"):
            rows.append((i["k"], i["text"]))
    end = len(rows) - page * per
    shown = rows[max(0, end - per):max(0, end)]
    if not shown:
        return send("پیام دیگری نیست")
    lines = [f"⚙ {fa(len(v))} ابزار: {short('، '.join(dict.fromkeys(v)), 120)}" if k == "tool"
             else ("👤 " + short(v, 300) if k == "user" else "🤖 " + short(v, 500)) for k, v in shown]
    nav = ([("⬅️ قدیمی‌تر", f"m:{sid}:{page + 1}")] if end > per else []) + \
          ([("➡️ تازه‌تر", f"m:{sid}:{page - 1}")] if page else []) + [("ℹ️ کارت نشست", "c:" + sid)]
    send(f"📜 {short(title(sid), 50)} · {fa(max(0, end - per) + 1)} تا {fa(end)} از {fa(len(rows))}\n\n"
         + "\n\n".join(lines), sid, **kb([nav]))


def on_project(i):
    cwd = pick(i, state["projects"])
    if not cwd:
        return send("فهرست پروژه‌ها کهنه شده؛ دوباره 📁 پروژه‌ها را بزنید.")
    draft, state["draft"] = state["draft"], None
    if draft:
        return start(cwd, draft)
    state["target"] = ("new", cwd)
    send(f"📁 {proj(cwd)}\n✍️ دستور را بنویسید تا کار تازه در این پروژه شروع شود.")


def pick(ref, items):
    ref = ref.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))
    return items[int(ref) - 1] if ref.isdigit() and 0 < int(ref) <= len(items) else None


def cmd_new(args):
    ref, _, prompt = args.partition(" ")
    cwd = pick(ref, state["projects"] or project_list()) or ref
    if not ref:
        return cmd_projects()
    if not prompt.strip():
        return send("نمونه: /new 2 تست‌ها را اجرا کن و خطاها را رفع کن\n(شماره از /projects، یا مسیر کامل پوشه)")
    start(cwd, prompt.strip())


def cmd_continue(args):
    ref, _, text = args.partition(" ")
    sid = pick(ref, state["sessions"]) or next((k for k in dash.INDEX.sessions if ref and k.startswith(ref)), None)
    if not ref:
        return cmd_sessions()
    if not sid or not text.strip():
        return send("نمونه: /continue 1 ادامه بده\n(شماره از /sessions یا چند حرف اول شناسه نشست)")
    continue_session(sid, text.strip())


def continue_session(sid, text, force=False):
    run = state["run"]
    if run and run.sid == sid and run.proc.poll() is None:
        return run.say(text)
    s = dash.INDEX.sessions.get(sid)
    if not s:
        return send("این نشست پیدا نشد")
    o = None if sid in state["own"] else dash.open_sessions().get(sid)
    with inbox_cv:
        waiting = sid in listening
        if waiting or (o and o["status"] != "idle"):   # open in the app and working: its Stop hook takes it
            inbox.setdefault(sid, []).append(text)
            inbox_cv.notify_all()
            return send("📨 به نشست باز در برنامه Claude داده شد." if waiting else
                        "📥 نشست در برنامه Claude در کار است؛ پیام در پایان همین نوبت به آن داده می‌شود.", sid)
    if o and not force:
        state["held"] = (sid, text)
        return send("⚪ این نشست در برنامه Claude باز و بی‌کار است؛ پیام تلگرام فقط به نشستی می‌رسد که در کار است یا منتظر"
                    " تلگرام مانده. در یک اجرای جدا (--resume) ادامه بدهم؟ آن‌وقت دو برنامه در یک نشست می‌نویسند.", sid,
                    **kb([[("▶️ اجرای جدا", "h:y"), ("✖️ نه", "h:n")]]))
    start(s["cwd"], text, resume=sid)


def on_held(choice):
    held, state["held"] = state["held"], None
    if not held:
        return send("پیامی منتظر نیست")
    if choice == "y":
        return continue_session(*held, force=True)
    send("ادامه داده نشد. پیام شما:\n" + held[1])


def cmd_stop(_=""):
    run = state["run"]
    if not run:
        return send("اجرایی در جریان نیست")
    run.stop()
    send("⏹ متوقف شد")


def set_alerts(on, where=""):
    state["alerts"] = on
    dash.save_local(alerts=on)
    with inbox_cv:
        inbox_cv.notify_all()   # reports off = back at the PC: let waiting Stop hooks end their sessions' turns
    send((f"🔔 گزارش‌ها روشن شد: محدودیت‌ها و ریست؛ و وقتی {fa(AWAY_AFTER / 60)} دقیقه با سیستم کار نکنید، اجازه‌ها،"
          " پرسش‌ها و پایان کار نشست‌های برنامه Claude." if on
          else "🔕 گزارش‌ها خاموش شد؛ فقط جواب کارهایی که از ربات می‌دهید می‌آید.") + where)


def cmd_alerts(_=""):
    set_alerts(not state["alerts"])


def cmd_dash(_=""):
    if not DASH_URL:
        return send('داشبورد در تلگرام تنظیم نشده؛ بخش "tunnel" در bot.json (راهنما در README).')
    send("📊 داشبورد AI Code Dash (فقط دیدن؛ تا وقتی این سیستم روشن است)",
         reply_markup={"inline_keyboard": [[{"text": "باز کردن داشبورد", "web_app": {"url": DASH_URL}}]]})


COMMANDS = {"start": cmd_help, "help": cmd_help, "usage": cmd_usage, "today": cmd_today, "sessions": cmd_sessions,
            "projects": cmd_projects, "status": cmd_status, "live": cmd_status, "new": cmd_new,
            "continue": cmd_continue, "stop": cmd_stop, "alerts": cmd_alerts, "dash": cmd_dash}
MENU = [("dash", "داشبورد در تلگرام"), ("status", "وضعیت اجرا و نشست‌های فعال"), ("sessions", "نشست‌های اخیر"), ("projects", "پروژه‌ها و کار تازه"),
        ("usage", "محدودیت‌ها و ریست"), ("today", "مصرف امروز"), ("new", "شروع کار تازه"),
        ("continue", "ادامه نشست"), ("stop", "توقف اجرا"), ("alerts", "گزارش‌ها روشن/خاموش"), ("help", "راهنما")]
BUTTONS = {"📊 وضعیت": cmd_status, "💬 نشست‌ها": cmd_sessions, "📁 پروژه‌ها": cmd_projects,
           "⏹ توقف": cmd_stop, "📈 مصرف": cmd_usage, "🔔 گزارش": cmd_alerts, "❓ راهنما": cmd_help}
MAIN_KB = {"keyboard": [[{"text": b} for b in list(BUTTONS)[:3]], [{"text": b} for b in list(BUTTONS)[3:]]],
           "resize_keyboard": True, "is_persistent": True}
CALLBACKS = {"c": on_session, "n": on_project, "x": cmd_stop, "h": on_held, "m": on_history}


def handle(u):
    q = u.get("callback_query")
    if q:
        if q.get("message", {}).get("chat", {}).get("id") != CHAT:
            return
        kind, _, rest = (q.get("data") or ":").partition(":")
        if kind == "p":
            key, _, choice = rest.partition(":")
            return tg("answerCallbackQuery", callback_query_id=q["id"],
                      text="" if answer(key, choice) else "این درخواست دیگر باز نیست")
        if kind == "q":
            key, i, pick = rest.split(":")
            ok = choose(key, int(i), pick if pick == "ok" else int(pick))
            return tg("answerCallbackQuery", callback_query_id=q["id"],
                      text="" if ok else "اول یک گزینه را بزنید" if pick == "ok" and key in pending else "این پرسش دیگر باز نیست")
        tg("answerCallbackQuery", callback_query_id=q["id"])
        dash.INDEX.refresh()
        return CALLBACKS[kind](rest) if kind in CALLBACKS else None
    m = u.get("message") or {}
    chat, text = m.get("chat", {}).get("id"), (m.get("text") or "").strip()
    if not CHAT:
        if m.get("chat", {}).get("type") != "private":
            return
        log(f"chat_id پیام‌دهنده: {chat}")
        return tg("sendMessage", chat_id=chat, text=f"شناسه گفت‌وگوی شما: {chat}\nآن را به‌عنوان chat_id در bot.json بگذارید و ربات را دوباره اجرا کنید.")
    if chat != CHAT or not text:
        return
    dash.INDEX.refresh()
    if text in BUTTONS:
        return BUTTONS[text]()
    if text.startswith("/"):
        cmd, _, args = text.partition(" ")
        fn = COMMANDS.get(cmd[1:].split("@")[0].lower())
        return fn(args.strip()) if fn else cmd_help()
    reply = (m.get("reply_to_message") or {}).get("message_id")
    run, target, oq = state["run"], state["target"], open_question()
    if oq:
        choose(*oq, typed=text)
    elif reply in msg_session:
        continue_session(msg_session[reply], text)
    elif target:
        state["target"] = None
        start(target[1], text) if target[0] == "new" else continue_session(target[1], text)
    elif alive(run):
        if run.busy:
            send("Claude هنوز مشغول است؛ پیام بعد از پایان کار فرستاده می‌شود.")
        run.say(text)
    elif state["last"]:
        send(f"↩️ ادامه آخرین نشست ربات ({state['last'][:8]})")
        continue_session(state["last"], text)
    else:
        state["draft"] = text
        cmd_projects()


# ---------------------------------------------------------------- background checks

def finished(last):
    """Tell the user, while away, about app sessions that just went from working to idle."""
    opened = dash.open_sessions()
    for k, o in opened.items():
        was, last[k] = last.get(k), o["status"]
        if was and was != "idle" and o["status"] == "idle" and k not in state["own"] and k not in listening and away():
            send(f"✅ نشست «{short(title(k, opened), 60)}» ({proj(o['cwd'])}) در برنامه Claude کارش تمام شد و منتظر شماست.", k)


TOOLS = {"codex": "Codex", "antigravity": "Antigravity"}


def tool_windows():
    """(key, name, window) of each fresh limit window of Claude Code, Codex and Antigravity."""
    v = dash.plan_limits()
    dash.record_limits(v)   # feeds the Analysis tab's limit estimates even while the dashboard is closed
    if not v.get("stale"):   # an old reading may belong to a window that has already reset
        yield from ((w["kind"], LIMIT_NAMES.get(w["kind"], w["kind"]), w) for w in v.get("windows", []))
    now = datetime.now().astimezone()
    for src, tool in TOOLS.items():
        ix = dash.SOURCES[src]
        ix.refresh()
        if not ix.files:   # not used on this PC
            continue
        v = dash.cli_limits(src)
        for w in [] if v.get("stale") else v["windows"]:
            reset, m = dash.parse_ts(w.get("resetsAt")), w.get("minutes") or 0
            if w["pct"] is None or reset and reset <= now:
                continue
            length = "هفتگی" if m == 10080 else f"{fa(m / 1440)} روزه" if m >= 1440 else f"{fa(m / 60)} ساعته" if m else ""
            yield f"{src}:{w['kind']}", " · ".join(filter(None, (tool, length, w.get("name")))), w


def alerts():
    """Report limits passing 80% / 95% and their reset. What was reported is kept in local.json, so a restart does
    not repeat it; a message that could not be sent is not recorded and is tried again at the next check."""
    old = dash.read_local().get("alerted", {})   # key -> window's reset time, last pct, highest reported
    kept = dict(old)
    for kind, name, w in tool_windows():
        pct, prev, reset = w["pct"] or 0, old.get(kind), dash.parse_ts(w.get("resetsAt"))
        since = prev and dash.parse_ts(prev["reset"])
        # the API's reset time wobbles by a second (19:29:59 / 19:30:00): only a big jump is a new window
        new = prev and (abs(reset - since) > timedelta(hours=1) if reset and since else reset != since)
        done = prev["done"] if prev and not new else 0
        if new and prev["pct"] >= 80:
            nxt = f" · ریست بعدی {when(w['resetsAt'])}" if reset else ""
            if not send(f"🔄 محدودیت {name} ریست شد · مصرف فعلی {fa(pct)}٪{nxt}"):
                continue
        top = max((th for th in (80, 95) if pct >= th), default=0)   # one message however many were passed at once
        if top > done:
            head = f"⛔ محدودیت {name} تمام شد (۱۰۰٪)" if pct >= 100 else f"⚠️ محدودیت {name} به {fa(pct)}٪ رسید"
            if send(f"{head} · ریست {when(w['resetsAt'])}"):
                done = top
        kept[kind] = {"reset": w.get("resetsAt") if new or not prev else prev["reset"], "pct": pct, "done": done}
    if kept != old:
        dash.save_local(alerted=kept)


def ticker():
    last, n = {}, 0
    while True:
        time.sleep(5)
        try:
            run = state["run"]
            if run:
                run.flush()
                if run.busy and alive(run) and not any(p["run"] is run for p in pending.values()):
                    tg("sendChatAction", chat_id=CHAT, action="typing")
                if not run.busy and time.time() - run.last > IDLE_CLOSE:
                    run.close()
            for k, p in list(pending.items()):
                if p["run"] and time.time() - p["t"] > ASK_TIMEOUT:   # hook prompts time out in hook_request
                    answer(k, "d", "⌛ بی‌پاسخ ماند؛ رد شد")
            if state["alerts"]:
                finished(last)
                if n % 12 == 0:
                    dash.INDEX.refresh()
                    alerts()
            n += 1
        except Exception as e:  # keep the bot alive
            log(f"ticker: {e}")


def main():
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # Windows consoles default to a legacy codepage
    if not TOKEN:
        sys.exit("bot.json پیدا نشد یا token ندارد (نمونه: bot.example.json)")
    dash.INDEX.refresh()
    dash.HOOKS["/api/hook/permission"] = hook_request
    dash.HOOKS["/api/hook/stop"] = stop_hook
    dash.REMOTE_AUTH = mini_app_ok
    start_tunnel()
    tg("setMyCommands", commands=[{"command": c, "description": d} for c, d in MENU])
    if DASH_URL and CHAT:   # the button beside the message box opens the dashboard
        tg("setChatMenuButton", chat_id=CHAT, menu_button={"type": "web_app", "text": "داشبورد", "web_app": {"url": DASH_URL}})
    threading.Thread(target=ticker, daemon=True).start()
    if not CHAT:
        log("chat_id در bot.json نیست (یا گروه است)؛ در گفت‌وگوی خصوصی به ربات پیام بدهید تا شناسه‌تان را بگوید.")
    log("bot running")
    offset, greeted = 0, not CHAT
    while True:
        # right after Windows starts the network may not be up yet: greet again until it gets through
        greeted = greeted or send("🤖 ربات AI Code Dash روشن شد. ❓ راهنما", reply_markup=MAIN_KB) is not None
        ups = tg("getUpdates", offset=offset, timeout=50, allowed_updates=["message", "callback_query"])
        if ups is None:
            time.sleep(5)
            continue
        for u in ups:
            offset = u["update_id"] + 1
            try:
                handle(u)
            except Exception as e:
                log(f"handle: {e}")
                if CHAT:
                    send(f"خطا: {e}")


if __name__ == "__main__":
    main()
