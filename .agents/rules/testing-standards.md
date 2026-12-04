# Testing Standards & Guidelines

This rule defines the TDD workflow, canonical test runner, and isolation rules for `llama-cpp-launchpad`.
(See also [AGENTS.md](../../AGENTS.md) and [tests/README.md](../../tests/README.md).)

---

## 1. Canonical Runner & Isolation

Always run tests via **`python tests/run.py`** (or `pytest`, `scripts\win\dev-test.ps1`, `scripts/unix/test.sh`).
Do **not** run bare `python -m unittest`: `tests/run.py` and `tests/conftest.py` isolate `STATE_FILE`, `MODELS_DIR`, `LP_RADAR_DIR`, and localhost proxy settings so tests never touch your real setup or fail behind host proxies.

```bash
# Fast TDD inner loop (skips slow Playwright & launcher subprocess suites; buffers passing stdout)
python tests/run.py --fast --quiet

# Targeted filter
python tests/run.py -k <text>

# Full suite (same runner CI uses)
python tests/run.py --quiet

# Flaky-test hunt (CI runs 3x)
python tests/run.py --repeat 3 --quiet

# Cross-OS persona simulation (mac, mac-intel, linux, linux-arm)
python tests/run.py --as mac --quiet

# Line + branch coverage of utils/ (requires coverage package)
python tests/run.py --cov --min 85

# Pytest (also isolates via tests/conftest.py)
pytest tests -q
```

Exit codes: `0` = all passed, `1` = a test failed, `2` = nothing ran or bad usage (0 tests is never a pass).
`SyntaxWarning`, `FutureWarning`, and `DeprecationWarning: invalid escape` are errors.

---

## 2. Offline & Environment Independence

- **Zero External Prerequisites**:
  Tests run offline without requiring a real `llama-server`, `llama-bench`, GPU, or internet connection.
  Browser layout checks (`tests/test_browser.py`) require Node + Playwright (`npm ci && npx playwright install chromium`) and skip locally with a reason otherwise; CI enforces them via `LP_REQUIRE_BROWSER=1`.
- **Machine Pinning (`Rule 2`)**:
  - Use `FakeProbe` (`tests/fakes.py`) for virtual filesystem, PATH, and command output across Windows, macOS, and Linux.
  - Use `tests/fake_llama_server.py` for real localhost subprocess server tests.
  - Use `tests/page_harness.js` and `tests/subpages_harness.js` for Node JS scenario checks on `ui/` pages.
  - Use `mock.patch` / `mock.patch.dict(os.environ, ...)` so host hardware, PATH, or proxies never affect test results.
  - Always clean up temp folders (`self.addCleanup(shutil.rmtree, temp_dir, True)`).

---

## 3. Verification Checklist

Before declaring work done:
1. New behavior or bug fix followed Red -> Green -> Refactor (`test-first`).
2. `python tests/run.py --quiet` passes with exit code `0` (and `test_source_audit` + `test_harness` pass).
3. Cross-OS personas pass (`python tests/run.py --as mac --quiet`, etc.) and `--repeat 3` shows no flakes.
4. `git status` shows no stray `.part`, `.tmp`, `.launchpad-state`, or `models/` files.
