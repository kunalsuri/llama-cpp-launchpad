# Security audit — 2026-12-06 14:17 UTC

Scope: the full repository at commit `85fe29d` (branch `claude/bold-edison-dkkfj2`).
Threat model: the tool runs on the user's own computer and listens only on 127.0.0.1. Attackers considered:
a hostile web page in the user's browser, another local user or program, hostile data from Hugging Face or GitHub,
and hostile model files. Later, the tool will reach the outside world through MCP, so findings that get worse
then are marked **MCP**.

## Summary

The codebase already has strong defences: standard-library only, an AST audit of every module, Host, Origin and
token checks, a strict CSP, safe archive extraction and SHA-256 checks. No leaked secrets and no known-vulnerable
dependencies were found.

- **Fixed in this change: 9 issues.** Each of the 8 runtime fixes has a test that failed first. The CI fix was checked
  by re-running zizmor.
- **Second pass:** all 9 open issues (A–I) were then worked on. 7 are fixed, 1 is partly done (B), and 1 is fixed
  for the setup page only (A). See [Second pass](#second-pass-items-ai-same-day).
- **First pass, open: 9 issues.** They needed design decisions. The two most important are an unauthenticated llama-server port
  and a guard that only reports after the fact. Both matter most once MCP arrives.

## Fixed

| # | Sev | Where | Problem | Fix |
|---|-----|-------|---------|-----|
| 1 | High | `utils/guard.py` `read_body` | A chunk size of `-1` became `read(-1)`, with no size limit and no end. Any local program could exhaust memory or hang the guard. | Negative sizes are refused (HTTP 413). |
| 2 | Med | `utils/ui_server.py` `download_commands` | Hugging Face repo and file names went unescaped into shell commands the user copies and pastes. A repo named `x$(cmd)` would run `cmd`. **MCP** | Names that are not plain Hugging Face names get no command. |
| 3 | Med | `utils/model_setup.py` `download` | Repo and file names were not checked. On Windows, `a\..\..\x` could write outside `models/`. **MCP** | New `hf_name_ok()` check. Bad names are refused before anything is written or fetched. |
| 4 | Med | `utils/model_setup.py` (3 network calls) | Redirects could go to plain `http://`. With no published SHA-256, the file would then be accepted on size alone. | Requests go through an opener that refuses any redirect away from https. |
| 5 | Med | `utils/gguf.py` `_value` | Arrays nested inside arrays had no depth limit. A small file raised `RecursionError`, which no caller catches. | Nesting is limited to 4 levels and raises `GGUFError` beyond that. |
| 6 | Low | `utils/llama_install.py` extraction | Archive file modes were copied as given, so `llama-server` could end up world-writable. | Modes are masked with `0o755`. |
| 7 | Low | `utils/guard.py` log | The audit log was created with the default umask, so other users could read it. | A new log is created with mode `0600`. |
| 8 | Low | `utils/hf_radar.py` `http_json` | Replies had no size limit. | Replies are capped at 64 MB. |
| 9 | Med | `.github/workflows/ci.yml` | Actions were not pinned, the token had default permissions, and checkout kept credentials. (Found by zizmor: 9 high and 9 medium findings.) | Actions are pinned to commit SHAs, `permissions: contents: read` is set, and checkout uses `persist-credentials: false`. zizmor now reports 0 findings. |

(Rows 1–8 are runtime fixes. Row 9 is CI hardening.)

## Second pass: items A–I (same day)

All nine open items below were then worked on. Each code change has a test that failed first.

| # | Status | What was done | Limits |
|---|--------|---------------|--------|
| A | Fixed (setup page) | When the setup page starts llama-server, it gets a random `--api-key` for each run (only if its `--help` lists the flag). The key never appears in the commands or logs the page shows. The guard sends the key upstream. **Open the chat** and the client snippets use the guarded address. The direct port now refuses `/v1` requests that lack the key. | `serve.sh` and `serve.ps1` (llama-server started from a terminal) still start it without a key. The tasks and translation pages depend on that. Open WebUI in Docker cannot use the guarded address, and `clients.py` says so. |
| B | Partly done | `LP_GUARD_MODE=block`: a tool call that breaks an alert-level rule is replaced by an assistant message and logged as "blocked". A reply too long to check is refused. The guard page shows the mode. | The default is still `log`. "Ask the user first" is not built. Its design is in [guides/security.md](guides/security.md). |
| C | Fixed | Rule spans are bounded, and text is scanned in overlapping 4000-character windows. A 2 MB hostile line scans in about the same time as harmless text. | The rules are still regexes: hints, not a barrier (this is documented). |
| D | Fixed (docs + one bug) | An unreadable last line stays reported as broken, and new entries start on a fresh line. The docs say what the chain cannot detect. | No HMAC key was added (this is documented). |
| E | Fixed | `EXTRA_ARGS` is checked against an allowlist of about 380 flags. The list is the same in `chat_server.py`, `serve.sh` and `serve.ps1`, and a test keeps the three in step. `LP_ALLOW_ANY_ARGS=1` turns the allowlist off. The download refusal and the `--host` rule always apply. More URL-download flags are now refused. | Nobody ran `serve.ps1` itself on Windows. CI runs the Python side. |
| F | Fixed | `/api/more`, `/api/llama` and `/api/radar?sync=1` need the page token. | — |
| G | Fixed | The setup and guard pages use `script-src 'nonce-…'`, with a new nonce per response. All other responses get `script-src 'none'`. | `style-src 'unsafe-inline'` is kept on purpose. The tasks and translation pages are served by llama-server, which sets its own headers. |
| H | Fixed | A release installed without a published checksum shows a visible warning on the setup page and in the install log. | It is a warning, not a refusal (as chosen). |
| I | Fixed | Every `.bat` sets `NoDefaultCurrentDirectoryInExePath=1` and uses `where $PATH:…`. | Checked by the Windows CI job only, not run by hand. |

## Open: recommended next (first pass; see the second pass above)

| # | Sev | Where | Problem | Suggested fix |
|---|-----|-------|---------|---------------|
| A | High | `utils/chat_server.py` | llama-server starts without `--api-key`. Its own port has no Host check, so a DNS-rebinding page or any local program can bypass the guard. **MCP** | Generate a per-run key, give it to the guard and the client snippets, and have the guard inject it. |
| B | Med | `utils/guard.py` relay/review | The guard checks replies only after it has forwarded them. A prompt-injected tool call such as `rm -rf` still reaches the agent. **MCP** | Before MCP: buffer tool-call replies and block or ask for confirmation. Use an allowlist of tool actions, not regexes alone. |
| C | Med | `utils/guard_rules.json` | The rules are regexes over the first 2 MB, so simple obfuscation bypasses them. Some `[^\n]*` patterns may be slow on long lines (not measured). | Treat the rules as hints, not as a barrier. Limit line length before scanning. |
| D | Med | `utils/guard.py` log chain | The SHA-256 chain has no key. Anyone who can write the file can cut the end or rebuild the whole file, and verification still passes. | Use an HMAC with a key stored outside the log, or record the tip somewhere else. |
| E | Med | `utils/chat_server.py` `unsafe_extra` | `EXTRA_ARGS` is checked against a denylist. Flags not on the list (e.g. MCP-proxy or SSL flags in newer llama-server builds) pass. I did not check which of these flags exist in the current llama-server. **MCP** | Switch to an allowlist. |
| F | Low | `utils/ui_server.py` | Some GET routes have side effects (`/api/radar?sync=1`, `/api/llama`, `/api/more`) and need no token. A web page can trigger them but cannot read the result. | Require the token, or make them POST. |
| G | Low | `utils/ui_server.py` CSP | `script-src 'unsafe-inline'` means the CSP gives no XSS protection. No DOM-XSS sink was found today. **MCP** | Use nonces or hashes for the inline scripts. |
| H | Low | `utils/llama_install.py` | With no published digest, a release is installed after a size check only, and the size comes from the same API reply. | Refuse installs that have no digest, or warn clearly. |
| I | Low | `scripts/win/*.bat` | A bare `python` / `py` call can run a planted `python.exe` from the current folder. | Use the full path that `where` returns. |

Minor items, not fixed: `.hardware.env` escaping is incomplete. Nothing sources it today. The `models/.part` and
router `.tmp` files use predictable names in shared folders. Exception text is returned to the setup page.

## Method

- **Second pass:** Opus split the work into 4 file-disjoint groups (A+E, B+C+D, F+G, H+I). 4 Sonnet agents each
  worked in their own git worktree. Opus reviewed each diff, merged the four branches, and wrote the A integration in
  `ui_server.py`: the key goes to the guard, and the chat link uses the guarded address.

- **Planning, checking and fixes:** Claude Opus (the main session). **Scanning:** 4 parallel Claude Sonnet
  sub-agents, one per trust boundary, all read-only (UI server and pages; guard and chat server; downloads, installer
  and GGUF; radar, detection and launchers). I checked each fixed finding in the code before fixing it, and I
  spot-checked the open ones. Open items A–I are confirmed in code. The impact estimates are not tested exploits.
- **Scanners:** bandit 1.9.4 (5 medium findings: 4 are `urlopen` scheme warnings, now covered by fix 4; 1 is a false
  positive, a `0.0.0.0` string comparison, not a bind), pip-audit (0), npm audit (0), gitleaks 8.24.3 (0 leaks),
  zizmor 1.33.1 (see fix 9).
- **Tests (Linux container):** `--repeat 3` passed (2229 runs). The `mac` and `linux-arm` personas passed.
  Coverage is 92% (the gate is 85%). Not run locally: the `mac-intel` and `linux` personas, real macOS and Windows,
  and the real-browser checks. These are left to CI.

## Not covered / I don't know

- **semgrep did not run**: its rule registry (semgrep.dev) is blocked in this environment.
- I did not read these in depth: `serve.bat`, `launchpad.bat`, `ui.bat`, the macOS `.command` files, the
  `dev-*.ps1` scripts, and the Node test harnesses.
- I do not know whether `--profile-args` can ever produce `--host` (serve.sh does not apply the `EXTRA_ARGS` check
  to it). The values come from the saved settings and are checked against `--help`, but I did not trace every path.
- No dynamic testing (fuzzing, live DNS-rebinding test) was done.

## References

- Anthropic. (2025). *How we built our multi-agent research system*.
  https://www.anthropic.com/engineering/multi-agent-research-system — the reason for an orchestrator plus narrow
  sub-agents with explicit scopes and output formats.
- zizmor audit documentation. https://docs.zizmor.sh/audits/
