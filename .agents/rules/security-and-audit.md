# Security & Source Audit Rules

This rule summarizes the security invariants enforced by [tests/test_source_audit.py](../../tests/test_source_audit.py).
Any modification to `utils/*.py` is subjected to static AST and source checks during test runs.
Violations cause immediate test failures.

---

## 1. Import Constraints

- **Rule**: All runtime code in `utils/*.py` must use Python Standard Library modules only.
- **Allowed Stdlib Imports**:
  `__future__`, `argparse`, `collections`, `csv`, `ctypes`, `datetime`, `glob`, `hashlib`, `http`, `importlib`, `io`, `json`, `os`, `pathlib`, `platform`, `re`, `secrets`, `shlex`, `shutil`, `statistics`, `struct`, `subprocess`, `sys`, `tarfile`, `threading`, `time`, `urllib`, `webbrowser`, `winreg`, `zipfile`.
- **Allowed Local Modules**:
  `chat_server`, `clients`, `compare`, `detect_tools`, `gguf`, `hardware`, `hf_discover`, `hf_radar`, `llama_install`, `local_models`, `model_setup`, `router`, `ui_server`.
- **Prohibited Modules**:
  Do **NOT** import `requests`, `numpy`, `torch`, `huggingface_hub`, `psutil`, `aiohttp`, `fastapi`, `pydantic`, or any third-party package.
  Do **NOT** import banned stdlib modules: `pickle`, `marshal`, `base64`, `socket`, `ftplib`, `smtplib`, `telnetlib`.

---

## 2. Dynamic Code & Shell Execution Constraints

- **Banned Built-ins**:
  Never call `eval()`, `exec()`, `compile()`, or `__import__()`.
- **Banned OS Execution**:
  Never call `os.system()`, `os.popen()`, `os.startfile()`, `os.spawn*()`, `os.fork()`, `os.exec*()`.
- **Subprocess Invocation**:
  - Never pass `shell=...` as a keyword argument to any function.
  - Subprocess calls (`run`, `Popen`, `call`, `check_output`) must take an argument list, **never** a string literal.
  - Programs executed via `run_cmd` must be in `ALLOWED_PROGRAMS`:
    `{"nvidia-smi", "sysctl", "--list-devices", "llama-server", "llama-bench"}`.
  - `chat_server.py` may only start `llama-server` (one `subprocess.Popen`) and query port ownership (`lsof`, `ss`, `netstat`, `tasklist`).
  - `llama_install.py` may run `llama-server --version` and `brew install llama.cpp`.

---

## 3. Network & Host Restrictions

- **Permitted Network Hosts**:
  Only `huggingface.co`, `github.com`, `api.github.com`, and `127.0.0.1` (`clients.py` is exempt from URL host scans because it imports only `__future__` and only builds config text).
- **HTTP Transport Rules**:
  - `model_setup.py`: exactly 3 `urllib.request.urlopen(` calls (`http_get`, `fetch_file`, `http_open`); headers restricted to `User-Agent` and `Range`; `data=` forbidden.
  - `hf_radar.py`: exactly 1 `urllib.request.urlopen(` call (`http_json`); GET only (`data=` forbidden).
  - `llama_install.py`: uses `build_opener(_GitHubOnly)` (`opener.open` once) refusing redirects off GitHub hosts.
- **No Personal Identifiers**:
  Never call `getpass()`, `gethostname()`, `getlogin()`, `platform.node()`, `platform.uname()`, `os.environ.copy()`, or `uuid.getnode()`.

---

## 4. Privacy & Filesystem Boundary Invariants

- **Personal Directory Access**:
  Never reference sensitive personal paths:
  `.ssh`, `.aws`, `.gnupg`, `Cookies`, `Login Data`, `id_rsa`, `.netrc`, `keychain`, `.bash_history`.
- **Per-Module Write & Delete Boundaries**:
  - `model_setup.py`: writes only to `models/` and `STATE_FILE` (`.launchpad-state`); `shutil.rmtree`, `os.remove`, `unlink`, `rmdir` forbidden.
  - `hardware.py`: writes only `.hardware.env` (`write_text` + `os.replace`).
  - `hf_radar.py`: writes only snapshot/history files inside `history_dir()` (`LP_RADAR_DIR` or `data/hf_history`); no deletes or subprocesses.
  - `llama_install.py`: unpacks releases into `bin/` via staging folder inside `bin/` (`shutil.rmtree` allowed only on `self.staging`).
  - `local_models.py`: the only module that deletes models (one `.unlink()` inside `models/` after `_inside()` verification).
  - `router.py`: writes only `.launchpad-models.ini` (`write_text` + `os.replace`).
  - `chat_server.py`, `compare.py`, `detect_tools.py`, `gguf.py`, `hf_discover.py`: write nothing (`gguf.py` opens files `"rb"` only).
  - `guard.py`: writes only its log (one `open(self.log_file, "a", ...)`); starts no program (it is handed `which`/`run`, and asks
    only for `lsof`, `ss`, `netstat`); its audit proxy listens on and connects to `127.0.0.1` only. Its detection patterns live in
    `utils/guard_rules.json` (data, not code), which is why the personal-path needles above may appear there.

## 4b. llama-server Launch Invariants

- `chat_server.ChatServer.command()` always passes `--host 127.0.0.1`; `serve.sh` and `serve.ps1` do the same.
- `chat_server.unsafe_extra()` (and the same checks in both serve scripts) refuse `EXTRA_ARGS` with a non-loopback `--host`
  (unless `LP_ALLOW_LAN=1`) or llama-server's own download flags (`-hf*`, `--hf-*`, `-mu`/`--model-url`, `-dr`/`--docker-repo`).

---

## 5. Code Obfuscation Prevention

- No hex-escaped sequences (`\x..\x..\x..`).
- Maximum line length capped at 200 characters.
- No null bytes (`\x00`) in source files.
