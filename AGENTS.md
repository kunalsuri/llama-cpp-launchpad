# AGENTS.md — llama-cpp-launchpad AI Agent Guide

This file is the **single source of truth** for AI agents and contributors working in `llama-cpp-launchpad`.
(`CLAUDE.md` points here; see [tests/README.md](tests/README.md) for the full test harness guide.)

---

## 1. Project Mission & Runtime Constraint

**`llama-cpp-launchpad`** is a zero-friction, cross-platform launcher, recommender, and runner for local LLMs powered by `llama.cpp`'s `llama-server`.

- **Core Mantra**: *"Local AI in one command."*
- **Target Platforms**: Windows (PowerShell 5.1+ / 7 & `.bat`), macOS (Bash & `.command`), and Linux (Bash).
- **Zero Third-Party Runtime Dependencies**: Everything inside `utils/` runs strictly on the **Python standard library** (Python 3.10+). No `pip` packages are permitted for the runtime application; `requirements.txt` and `package.json` are for developer/test tooling only.

---

## 2. Repository Layout

```text
llama-cpp-launchpad/
├── AGENTS.md                  # Canonical agent guide and numbered rules (this file)
├── CLAUDE.md                  # Pointer to AGENTS.md
├── README.md                  # End-user documentation
├── pytest.ini                 # Pytest config (promotes SyntaxWarning/FutureWarning/invalid escape to errors)
├── requirements.txt           # Developer Python dependencies only (pytest, coverage)
├── package.json               # Developer Node dependencies only (Playwright, xterm for browser tests/docs-media)
├── .github/workflows/ci.yml   # Matrix CI: {ubuntu, macos, windows} x {3.10, 3.13}, coverage, personas, real browser
├── .agents/                   # Shared agent rules and skills (agentskills.io)
│   ├── rules/                 # code-style.md, security-and-audit.md, testing-standards.md
│   └── skills/                # audit-codebase, dev-environment, hardware-diagnostics, hf-radar, lessons-learnt, manage-catalog, run-tests
├── .claude/                   # Claude Code permissions and workflow skills (test-first, pre-push)
├── utils/                     # Core runtime modules (Python standard library ONLY)
│   ├── model_setup.py         # Main CLI wizard, model downloads, speed test, update checker, profile args
│   ├── hardware.py            # Hardware profiling (RAM, CPU, GPU, CUDA driver version, .hardware.env)
│   ├── hf_discover.py         # Pure-logic Hugging Face Hub model evaluation/ranking (zero I/O)
│   ├── hf_radar.py            # Live HF GGUF radar, cluster classification, and historical snapshots
│   ├── ui_server.py           # Localhost HTTP setup server (127.0.0.1, X-LP-Token, Host/Origin checks, strict CSP)
│   ├── chat_server.py         # Lifecycle manager for llama-server (start, /health polling, logs, stop, busy-port lookup)
│   ├── guard.py               # Guard: llama-server socket watch, agent audit proxy, chat-template check, hash-chained log
│   ├── guard_rules.json       # The guard's rules (regex + examples it must catch and must not)
│   ├── compare.py             # Side-by-side multi-model prompt benchmark runner via chat_server
│   ├── detect_tools.py        # Read-only detector for Ollama, llama.cpp, LM Studio, Unsloth (Probe abstraction)
│   ├── gguf.py                # Read-only GGUF binary header parser and KV cache memory estimator
│   ├── llama_install.py       # Official ggml-org/llama.cpp release installer/updater into bin/
│   ├── local_models.py        # Safe models/ scanner, projector pairing, and constrained model deletion
│   ├── router.py              # llama-server router mode preset INI writer (.launchpad-models.ini)
│   ├── clients.py             # Config snippets for OpenAI-API clients, Open WebUI, Continue, and aider
│   └── models.catalog         # Curated pipe-delimited catalog of public GGUF models
├── ui/                        # Single-file vanilla HTML/CSS/JS interfaces (no build step, no external CDNs)
│   ├── setup/index.html       # Setup, model radar, installed tools, My models, Compare, Router, Chat launcher
│   ├── guard/index.html       # Guard page (/guard): status, connections, agent activity, events, check-it-yourself
│   ├── tasks/index.html       # Summarize, Explain code, Rewrite UI with file drop and browser history
│   └── translation/index.html # Translation UI with vous/tu switch and browser history
├── scripts/                   # Platform launchers and dev scripts (must maintain cross-OS parity)
│   ├── win/                   # Windows .bat, serve.ps1, dev-setup.ps1, dev-test.ps1, dev-run-ui.ps1
│   ├── unix/                  # Linux/macOS .sh launchers + test.sh
│   └── mac/                   # Double-clickable macOS .command wrappers (mode 100755)
├── tools/docs-media/          # Real-program screenshot/GIF/video capture & manifest validation (capture.py)
├── data/hf_history/           # Radar historical snapshots (snapshots/, latest.json, previous.json, history.jsonl)
├── models/                    # Target directory for downloaded .gguf models (git-ignored)
└── tests/                     # Offline test suite, AST source audit, harness checks, fakes, and JS harnesses
    ├── run.py                 # Canonical test runner on every OS and CI (isolates state, models, radar, proxies)
    ├── conftest.py            # Pytest safety net reusing run.isolate_user_state()
    ├── fakes.py               # FakeProbe virtual machine for cross-OS testing without executing host tools
    ├── fake_llama_server.py   # Real localhost subprocess stand-in for llama-server
    ├── page_harness.js        # Node fake-DOM scenario harness for ui/setup/index.html
    ├── subpages_harness.js    # Node fake-DOM scenario harness for ui/tasks/index.html & ui/translation/index.html
    ├── guard_harness.js       # Node fake-DOM scenario harness for ui/guard/index.html
    ├── browser_check.js       # Playwright Chromium layout/flow check for setup page (run via test_browser.py)
    ├── tasks_check.js         # Playwright Chromium check for ui/tasks/index.html
    ├── translation_check.js   # Playwright Chromium check for ui/translation/index.html
    ├── test_source_audit.py   # Static AST security and sandbox audit over utils/*.py
    ├── test_harness.py        # Mechanical enforcement of repo/TDD/launcher/CI invariants
    └── test_*.py              # Module, docs, and browser test suites (one test_<name>.py per utils/<name>.py)
```

---

## 3. Golden Rules (Each Exists Because It Caused a Real Bug)

1. **Test first.** Write the test, watch it fail for the right reason, then fix. Bug fix = a test that reproduces the bug.
2. **Tests must not depend on the machine running them.** Pin platform, chip, env vars, proxy vars, and PATH (`tests/fakes.py`, `mock.patch`, `tests/run.py` isolation). Never rely on host OS or hardware. Verify with `python tests/run.py --as mac|mac-intel|linux|linux-arm`.
3. **"Installed" is not "can run".** Never show a command, button, or claim unless the exact program it needs was found. Say what is missing instead.
4. **State machines need scenario tests, not string checks.** Test UI scripts with `tests/page_harness.js`, `tests/subpages_harness.js` and `tests/guard_harness.js` (and `tests/browser_check.js` in CI), not by grepping HTML.
5. **Log misses as well as hits.** Any search or discovery check must record where it looked and found nothing.
6. **Never rebuild arguments by guessing how the user typed them.** Use parsed values (`--min 85` and `--min=85`).
7. **Launchers keep the tool's exit status.** Save `$?` / `%errorlevel%` before any pause or cleanup, then return it (enforced by `test_harness.TestLauncherExitStatus`).
8. **Read request bodies before refusing a request**, or clients get a connection reset instead of the HTTP error.
9. **Test servers write in small chunks (64 KB).** One huge write stalls and resets on Windows loopback.
10. **Do not write Python or code through shell heredocs.** Escapes (`\n`, `\w`, `\x1b`) get eaten. Use file Edit/Write tools. `tests/run.py` and `pytest.ini` promote `SyntaxWarning` / invalid escapes to errors.
11. **A passing local run is not enough.** Windows/Linux passing does not cover macOS or real browsers. Push and inspect CI (`.github/workflows/ci.yml`) before saying "done"; report plainly which platforms or checks were not run locally.
12. **Keep `utils/` standard library only and within module audit boundaries** (`tests/test_source_audit.py` and `tests/test_harness.py`).

---

## 4. Canonical Commands

> **Important:** Always run tests with **`python tests/run.py`** (or `pytest`, `scripts\win\dev-test.ps1`, `scripts/unix/test.sh`). Do **not** run bare `python -m unittest`: it skips `tests/run.py` / `conftest.py` temp isolation, fails `TestSuiteLeavesTheProjectAlone`, and writes `.launchpad-state` to the checkout.

### Testing & Verification
```bash
# Fast TDD inner loop (skips slow Playwright/launcher subprocess suites, buffers passing stdout)
python tests/run.py --fast --quiet

# Targeted test filter
python tests/run.py -k <pattern>

# Full suite (same runner CI uses)
python tests/run.py --quiet

# Flaky-test hunt (CI runs 3x)
python tests/run.py --repeat 3 --quiet

# Cross-OS persona simulation (mac, mac-intel, linux, linux-arm)
python tests/run.py --as mac --quiet

# Line + branch coverage of utils/ (requires coverage in .venv / Python)
python tests/run.py --cov --min 85

# Static AST security audit
python tests/run.py -k test_source_audit

# Pytest (also isolates state/models/radar/proxies via tests/conftest.py)
pytest tests -q
```

### Hardware & CLI Diagnostics
```bash
python utils/hardware.py --print
python utils/model_setup.py --list
python utils/model_setup.py --ui --no-browser --port 8765
python utils/detect_tools.py --json
python utils/hf_radar.py --history --cli
```

### Environment Variable Overrides
- `LP_RAM_MB`, `LP_VRAM_MB`, `LP_GPU_USABLE`: Override detected RAM, VRAM, or GPU usability (`1`/`0`).
- `MODELS_DIR`, `STATE_FILE`, `LP_RADAR_DIR`: Override storage locations (pinned to temp dirs during tests).
- `LLAMA_SERVER`, `LLAMA_BENCH`, `PORT`, `EXTRA_ARGS`: Explicit binary paths, server port, and extra flags.
- `LP_ALLOW_LAN`: `1` allows a non-loopback `--host` in `EXTRA_ARGS` (refused otherwise, as are llama-server's own download flags).
- `LP_GUARD_LOG`: The guard's log file (pinned to a temp dir during tests).
- `LP_ALLOW_ANY_ARGS`: `1` turns off the `EXTRA_ARGS` allowlist (download flags and the `--host` rule still apply).
- `LP_GUARD_MODE`: `log` (default) or `block`: block tool calls that match an alert-level guard rule.

---

## 5. Associated Rules & Skills

- Rules in `.agents/rules/`:
  - [code-style.md](.agents/rules/code-style.md) — Python 3.10+ idioms, cross-OS parity, and vanilla UI/CSP conventions.
  - [security-and-audit.md](.agents/rules/security-and-audit.md) — Complete specification of `tests/test_source_audit.py`.
  - [testing-standards.md](.agents/rules/testing-standards.md) — Runner usage, test doubles, isolation, and TDD standards.
- Skills in `.agents/skills/` and `.claude/skills/`:
  - `.claude/skills/test-first` and `.claude/skills/pre-push` — Red-Green-Refactor workflow and pre-push matrix.
  - `.agents/skills/audit-codebase`, `run-tests`, `manage-catalog`, `hardware-diagnostics`, `dev-environment`, `hf-radar`, `lessons-learnt`.
