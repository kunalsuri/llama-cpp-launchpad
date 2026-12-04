---
name: run-tests
description: >-
  Use this skill when running the full test suite or targeted test modules for
  llama-cpp-launchpad, debugging test failures, or validating changes across hardware
  detection, discovery, setup, and UI server components.
license: MIT
compatibility: Python 3.10+ (Windows, macOS, Linux)
metadata:
  standard: agentskills.io
---

# Run Tests Skill

This skill provides the standard runbook for executing, filtering, and debugging tests in `llama-cpp-launchpad` using [tests/run.py](../../../tests/run.py).

## Test Suite Overview

The repository uses `tests/run.py` (standard library only, offline-safe, isolates `STATE_FILE`, `MODELS_DIR`, `LP_RADAR_DIR`, and localhost proxy settings).

| Area | Files |
|------|-------|
| Source audit & harness invariants | `tests/test_source_audit.py`, `tests/test_harness.py` |
| Core setup & hardware | `tests/test_model_setup.py`, `tests/test_hardware.py`, `tests/test_gguf.py` |
| Hugging Face discovery & radar | `tests/test_hf_discover.py`, `tests/test_hf_radar.py` |
| Server, compare, router, tools, install | `tests/test_ui_server.py`, `tests/test_chat_server.py`, `tests/test_compare.py`, `tests/test_router.py`, `tests/test_local_models.py`, `tests/test_detect_tools.py`, `tests/test_llama_install.py`, `tests/test_clients.py` |
| UI JS & browser checks | `tests/page_harness.js`, `tests/subpages_harness.js`, `tests/test_browser.py`, `tests/browser_check.js`, `tests/tasks_check.js`, `tests/translation_check.js` |
| Documentation & media | `tests/test_docs.py`, `tests/test_docs_media.py` |

> **Do not run bare `python -m unittest`**: it skips `tests/run.py` isolation, fails `TestSuiteLeavesTheProjectAlone`, and writes `.launchpad-state` to the checkout.

---

## Execution Procedures

### 1. Fast Inner Loop (TDD Edits)
```bash
python tests/run.py --fast --quiet
```

### 2. Run the Complete Suite
```bash
# Canonical runner (same on every OS and CI)
python tests/run.py --quiet

# Windows PowerShell wrapper (uses .venv pytest)
scripts\win\dev-test.ps1

# Unix/macOS wrapper
./scripts/unix/test.sh --quiet
```

### 3. Filter, Cross-OS Personas, Flake Check, Coverage
```bash
python tests/run.py -k test_hardware
python tests/run.py --as mac --quiet
python tests/run.py --repeat 3 --quiet
python tests/run.py --cov --min 85
```

---

## Troubleshooting Test Failures

1. **Browser tests skipped locally**:
   - `TestBrowser` and `TestPageHistoryAndFiles` skip unless Node + Playwright Chromium are installed (`npm ci && npx playwright install chromium`). CI enforces them with `LP_REQUIRE_BROWSER=1`.
2. **Mocking leaks or unstopped patches**:
   - Register `unittest.mock.patch` objects with `self.addCleanup(patcher.stop)` or use `with` context managers.
3. **Environment pollution**:
   - Use `mock.patch.dict(os.environ, ...)` and `FakeProbe` (`tests/fakes.py`) rather than relying on host PATH, RAM, or proxies.
