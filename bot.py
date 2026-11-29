#!/usr/bin/env python3
"""ClaudeDash Telegram bot: dashboard reports, start/continue Claude Code runs, approve tools.

    python bot.py            (settings in bot.json next to this file; see bot.example.json)

Only the chat_id in bot.json is served. Runs use `claude -p` with the stream-json SDK protocol,
so every permission prompt of a run arrives here and is answered with Telegram buttons.
Stdlib only; reuses the dashboard's parsing from server.py.
"""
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
from datetime import datetime
from pathlib import Path

import server as dash

CFG = dash.read_json(dash.HERE / "bot.json")
TOKEN, CHAT = CFG.get("token"), int(CFG.get("chat_id") or 0)
IDLE_CLOSE = 30 * 60      # close a finished run's process after this long without a message
ASK_TIMEOUT = 15 * 60     # unanswered permission prompts are denied after this long

FA = str.maketrans("0123456789.", "۰۱۲۳۴۵۶۷۸۹٫")
WEEKDAYS = ["دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه"]
LIMIT_NAMES = {"session": "۵ ساعته", "weekly_all": "هفتگی", "weekly_opus": "هفتگی Opus", "weekly_sonnet": "هفتگی Sonnet"}

state = {"run": None, "sessions": [], "projects": [], "alerts": True, "own": set(),  # own: sessions the bot ran
         "target": None,   # ("new", cwd) or ("sid", session id): where the next plain message goes
         "draft": None,    # a task typed before a project was chosen
         "last": None}     # the bot's last session, continued by a plain message when nothing else is open
msg_session = {}          # telegram message_id -> Claude session id (reply to continue it)
pending = {}              # key -> open permission prompt
keys = itertools.count(1)


def log(s):
    print(datetime.now().strftime("%H:%M:%S"), s, flush=True)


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
    day = "" if dt.date() == now.date() else WEEKDAYS[dt.weekday()] + " "
    return f"{day}{dt.strftime('%H:%M').translate(FA)} ({dur((dt - now).total_seconds())} دیگر)"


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
    if CFG.get("claude"):
        return CFG["claude"]
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "Claude-3p" / "claude-code"
    exes = sorted(base.glob("*/*/claude.exe"), key=lambda p: p.stat().st_mtime)
    return str(exes[-1]) if exes else shutil.which("claude") or "claude"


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
        self.cwd, self.sid, self.busy, self.last = cwd, resume, True, time.time()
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
            if t == "system" and d.get("subtype") == "init" and self.sid != d.get("session_id"):
                self.sid = state["last"] = d.get("session_id")
                state["own"].add(self.sid)
                send(f"▶️ شروع در {self.cwd}\nنشست {self.sid[:8]}", self.sid)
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


def ask(run, request_id, r):
    key = str(next(keys))
    name, inp = r.get("display_name") or r.get("tool_name"), r.get("input") or {}
    text = f"🔐 اجازه برای {name}\n{describe(r.get('tool_name'), inp)}"
    row = [{"text": "✅ اجازه", "callback_data": f"p:{key}:a"}, {"text": "❌ رد", "callback_data": f"p:{key}:d"}]
    if r.get("permission_suggestions"):
        row.insert(1, {"text": "✅ همیشه در این نشست", "callback_data": f"p:{key}:s"})
    mid = send(text, run.sid, reply_markup={"inline_keyboard": [row]})
    pending[key] = {"run": run, "req": request_id, "input": inp, "sugg": r.get("permission_suggestions"),
                    "mid": mid, "text": text, "t": time.time()}


def answer(key, choice, note=None):
    p = pending.pop(key, None)
    if not p:
        return False
    if choice in ("a", "s"):
        resp = {"behavior": "allow", "updatedInput": p["input"]}
        if choice == "s":
            resp["updatedPermissions"] = p["sugg"]
    else:
        resp = {"behavior": "deny", "message": "The user denied this from Telegram."}
    p["run"].write({"type": "control_response",
                    "response": {"subtype": "success", "request_id": p["req"], "response": resp}})
    verdict = note or {"a": "✅ اجازه داده شد", "s": "✅ اجازه داده شد (همیشه در این نشست)", "d": "❌ رد شد"}[choice]
    if p["mid"]:
        tg("editMessageText", chat_id=CHAT, message_id=p["mid"], text=p["text"][:3900] + "\n\n" + verdict)
    return True


def start(cwd, prompt, resume=None):
    old = state["run"]
    if old and old.busy:
        return send("یک اجرا هنوز در جریان است؛ اول /stop یا صبر کنید تا تمام شود.")
    if old:
        old.close()
    if not Path(cwd).is_dir():
        return send(f"پوشه پیدا نشد: {cwd}")
    state["run"] = Run(cwd, prompt, resume)


# ---------------------------------------------------------------- commands

def cmd_help(_=""):
    send("کار با نشست‌ها:\n"
         "• کار تازه: دستور را بنویسید و پروژه را انتخاب کنید (یا اول 📁 پروژه‌ها).\n"
         "• ادامه: 💬 نشست‌ها، یک نشست را بزنید و پیامتان را بنویسید؛ یا به هر پیام آن نشست پاسخ دهید.\n"
         "• پیام ساده به اجرای باز، یا اگر بسته است به آخرین نشست ربات می‌رود.\n"
         "• 📊 وضعیت: کار فعلی، اجازه‌های منتظر و نشست‌های فعال دیگر.\n\n"
         "دستورها: /status /sessions /projects /usage /today /stop /alerts\n"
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
    send("نشست‌های اخیر؛ یکی را بزنید تا وضعیتش را ببینید و ادامه دهید:",
         **kb([[(f"{fa(i)}. {short(s['title'] or s['prompt'] or s['id'], 38)} · {proj(s['projectName'])} · {ago(s['last'])}",
                 "c:" + s["id"])] for i, s in enumerate(rows, 1)]))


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


def run_state(run):
    if any(p["run"] is run for p in pending.values()):
        return "🔐 منتظر اجازه شما (پیام بالا)"
    if run.busy:
        return (f"🟢 در حال کار · {dur(time.time() - run.started)} · {fa(run.ntools)} ابزار"
                + (f"\n   آخرین: {short(run.last_tool, 90)}" if run.last_tool else ""))
    return f"⏸ منتظر پیام شما · {dur(time.time() - run.last)}"


def session_card(sid):
    s = dash.INDEX.sessions.get(sid)
    if not s:
        return "این نشست پیدا نشد"
    main = [f for f in s["files"] if "subagents" not in Path(f).parts]
    items = dash.conversation(main[0]) if main else []
    run = state["run"]
    if alive(run) and run.sid == sid:
        st = run_state(run)
    else:
        idle = time.time() - max((Path(f).stat().st_mtime for f in s["files"] if Path(f).exists()), default=0)
        st = ("🟢 جای دیگری (برنامه Claude) در حال کار است؛ ادامه از ربات را بگذارید برای بعد" if idle < 120
              else f"⚪ آخرین فعالیت {dur(idle)} پیش")
    tool = next((i for i in reversed(items) if i["k"] == "tool"), None)
    text = next((i for i in reversed(items) if i["k"] == "assistant"), None)
    lines = [f"💬 {short(s['title'] or s['prompt'] or sid, 70)}",
             f"📁 {proj(s['projectName'])} · {sid[:8]} · {usd(s['cost'])}", st]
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
    act = [a for a in dash.live(30)["active"] if not (alive(run) and a["id"] == run.sid)][:8]
    if act:
        lines.append("\nنشست‌های فعال دیگر (برای وضعیت و ادامه بزنید):")
        rows += [[(f"{'🟢' if a['idleSec'] < 120 else '⚪'} {short(a['title'], 36)} · {proj(a['project'])} · {dur(a['idleSec'])}",
                   "c:" + a["id"])] for a in act]
    send("\n".join(lines), **kb(rows))


def on_session(sid):
    state["target"] = ("sid", sid)
    send(session_card(sid) + "\n\n✍️ پیام بعدی شما این نشست را ادامه می‌دهد.", sid, **kb([[("🔄 به‌روز کن", "c:" + sid)]]))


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


def continue_session(sid, text):
    run = state["run"]
    if run and run.sid == sid and run.proc.poll() is None:
        return run.say(text)
    s = dash.INDEX.sessions.get(sid)
    if not s:
        return send("این نشست پیدا نشد")
    start(s["cwd"], text, resume=sid)


def cmd_stop(_=""):
    run = state["run"]
    if not run:
        return send("اجرایی در جریان نیست")
    run.stop()
    send("⏹ متوقف شد")


def cmd_alerts(_=""):
    state["alerts"] = not state["alerts"]
    send("هشدارها " + ("روشن شد" if state["alerts"] else "خاموش شد"))


COMMANDS = {"start": cmd_help, "help": cmd_help, "usage": cmd_usage, "today": cmd_today, "sessions": cmd_sessions,
            "projects": cmd_projects, "status": cmd_status, "live": cmd_status, "new": cmd_new,
            "continue": cmd_continue, "stop": cmd_stop, "alerts": cmd_alerts}
MENU = [("status", "وضعیت اجرا و نشست‌های فعال"), ("sessions", "نشست‌های اخیر"), ("projects", "پروژه‌ها و کار تازه"),
        ("usage", "محدودیت‌ها و ریست"), ("today", "مصرف امروز"), ("new", "شروع کار تازه"),
        ("continue", "ادامه نشست"), ("stop", "توقف اجرا"), ("alerts", "هشدارها روشن/خاموش"), ("help", "راهنما")]
BUTTONS = {"📊 وضعیت": cmd_status, "💬 نشست‌ها": cmd_sessions, "📁 پروژه‌ها": cmd_projects,
           "⏹ توقف": cmd_stop, "📈 مصرف": cmd_usage, "❓ راهنما": cmd_help}
MAIN_KB = {"keyboard": [[{"text": b} for b in list(BUTTONS)[:3]], [{"text": b} for b in list(BUTTONS)[3:]]],
           "resize_keyboard": True, "is_persistent": True}
CALLBACKS = {"c": on_session, "n": on_project, "x": cmd_stop}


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
        tg("answerCallbackQuery", callback_query_id=q["id"])
        dash.INDEX.refresh()
        return CALLBACKS[kind](rest) if kind in CALLBACKS else None
    m = u.get("message") or {}
    chat, text = m.get("chat", {}).get("id"), (m.get("text") or "").strip()
    if not CHAT:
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
    run, target = state["run"], state["target"]
    if reply in msg_session:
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

seen_reset = {}


def alerts(seen, idle, first):
    l = dash.plan_limits()
    for w in l.get("windows", []):
        name, reset = LIMIT_NAMES.get(w["kind"], w["kind"]), (w.get("resetsAt") or "")[:16]
        for th in (80, 95):
            if w["pct"] is not None and w["pct"] >= th and (w["kind"], reset, th) not in seen:
                seen.add((w["kind"], reset, th))
                send(f"⚠️ محدودیت {name} به {fa(w['pct'])}٪ رسید · ریست {when(w['resetsAt'])}")
        prev = seen_reset.get(w["kind"])
        if prev and prev[0] != reset and prev[1] >= 80:
            send(f"🔄 محدودیت {name} ریست شد ({fa(w['pct'])}٪).")
        seen_reset[w["kind"]] = (reset, w["pct"] or 0)
    for a in dash.live(15)["active"]:
        if a["id"] in state["own"] or idle.get(a["id"]) == a["mtime"] or not 120 <= a["idleSec"] < 900:
            continue
        idle[a["id"]] = a["mtime"]
        if not first:
            send(f"💤 نشست «{short(a['title'], 60)}» ({proj(a['project'])}) {dur(a['idleSec'])} است کاری نکرده؛"
                 " تمام شده یا منتظر شماست.", a["id"])


def ticker():
    seen, idle, n = set(), {}, 0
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
                if time.time() - p["t"] > ASK_TIMEOUT:
                    answer(k, "d", "⌛ بی‌پاسخ ماند؛ رد شد")
            if n % 12 == 0 and state["alerts"]:
                dash.INDEX.refresh()
                alerts(seen, idle, first=n == 0)
            n += 1
        except Exception as e:  # keep the bot alive
            log(f"ticker: {e}")


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # Windows consoles default to a legacy codepage
    if not TOKEN:
        sys.exit("bot.json پیدا نشد یا token ندارد (نمونه: bot.example.json)")
    dash.INDEX.refresh()
    tg("setMyCommands", commands=[{"command": c, "description": d} for c, d in MENU])
    threading.Thread(target=ticker, daemon=True).start()
    if CHAT:
        send("🤖 ربات ClaudeDash روشن شد. ❓ راهنما", reply_markup=MAIN_KB)
    else:
        log("chat_id در bot.json نیست؛ یک پیام به ربات بفرستید تا شناسه‌تان را بگوید.")
    log("bot running")
    offset = 0
    while True:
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
