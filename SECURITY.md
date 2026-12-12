# Security

## Reporting a vulnerability

Please do not open a public issue. Use **Security → Report a vulnerability** on this repository
([private report](https://github.com/akmfad1/ClaudeDash/security/advisories/new)). Persian or English is fine.

Do not include real tokens, `bot.json` or conversation text in a report.

Only the latest release gets fixes.

## Known limits

- The dashboard has no login. Do not run it on a PC shared with other Windows accounts.
- The Telegram bot trusts whoever controls your Telegram account.
- With Codex or Antigravity installed, the dashboard runs the `codex` and `agy` found in `PATH` in the background to read
  their limits. It reads their local session files, never their login tokens.
- The optional mini app tunnel (`tunnel` in `bot.json`) makes the dashboard page reachable on your frps domain. Its data
  needs Telegram-signed `initData` for your bot and chat; anyone holding the frps token can claim subdomains there.

See the security notes in [README.md](README.md).
