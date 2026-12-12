---
name: release
description: Build a new AI Code Dash version and publish it as a GitHub release (release.bat)
argument-hint: "[1.2.3]"
disable-model-invocation: true
---

Publish an AI Code Dash release with as few tool calls as possible. Do not read source files.

1. Version: `$ARGUMENTS`. If empty, run `git describe --tags --abbrev=0` and ask which version with
   AskUserQuestion (next patch recommended; `1.0.0` when there is no tag yet).
2. `VERSION` in `server.py` must equal it (find the line with Grep). If it differs, change it and commit that
   change alone as `Version <version>`.
3. Run once, with a 10 minute timeout (PowerShell):
   `cmd /c ".\release.bat <version> 2>&1" | Select-Object -Last 15`
4. Success: reply with the release URL from the output. Failure: show the last lines and stop; do not fix,
   commit or retry without asking.

Typing `/release` is the go-ahead to push master and publish; nothing else is.
