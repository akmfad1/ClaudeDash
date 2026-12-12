#!/usr/bin/env python3
"""Claude Code status line command. Claude Code passes it the plan limits (rate_limits: five_hour / seven_day,
Pro/Max only) after each reply; this saves them next to this file as statusline.json, so AI Code Dash reads them
instead of asking Anthropic's server while Claude Code is in use, and prints a short status line.

~/.claude/settings.json:  "statusLine": {"type": "command", "command": "python \"<this folder>/statusline.py\""}

Claude Code in the terminal runs it; the desktop app does not, so the dashboard still falls back to the server.
"""
import json
import os
import sys
import time
from pathlib import Path

try:
    j = json.loads(sys.stdin.buffer.read() or b"{}")
except ValueError:
    j = {}
rl = j.get("rate_limits") or {}
if rl:
    out = Path(__file__).with_name("statusline.json")
    tmp = out.with_suffix(".tmp")
    try:   # write then rename, so the dashboard never reads half a file
        tmp.write_text(json.dumps({"at": time.time(), "rate_limits": rl}), "utf-8")
        os.replace(tmp, out)
    except OSError:
        pass
parts = [(j.get("model") or {}).get("display_name")]
for key, name in (("five_hour", "5h"), ("seven_day", "week")):
    pct = (rl.get(key) or {}).get("used_percentage")
    if pct is not None:
        parts.append(f"{name} {pct:.0f}%")
sys.stdout.buffer.write(" · ".join(p for p in parts if p).encode("utf-8") + b"\n")   # not the console code page
