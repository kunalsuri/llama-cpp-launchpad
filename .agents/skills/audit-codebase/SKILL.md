---
name: audit-codebase
description: >-
  Use this skill to audit Python code in utils/ against the strict AST security rules
  in tests/test_source_audit.py, ensuring standard library purity, no shell or dynamic code,
  and strict host and subprocess whitelisting.
license: MIT
compatibility: Python 3.10+ (Windows, macOS, Linux)
metadata:
  standard: agentskills.io
---

# Audit Codebase Skill

This skill guides the agent through verifying that changes to `utils/*.py` comply with [tests/test_source_audit.py](../../../tests/test_source_audit.py) and [.agents/rules/security-and-audit.md](../../../.agents/rules/security-and-audit.md).

## When to Use
- Whenever modifying or creating any file in `utils/`.
- Before completing any task involving runtime Python code.
- When an import error, banned function warning, or test failure occurs in `test_source_audit.py`.

## Audit Procedure

### Step 1: Run the Static AST Audit Test
```bash
python tests/run.py -k test_source_audit
```

### Step 2: Analyze Violations (If Any)

| Failure Type | Root Cause | Remediation |
|--------------|------------|-------------|
| `unexpected import '...'` | Unapproved stdlib or third-party package imported. | Remove third-party imports. Check `ALLOWED_IMPORTS` in `tests/test_source_audit.py`. |
| `calls eval() / exec() / compile()` | Dynamic code execution attempted. | Replace with static mappings or explicit dispatch. |
| `passes shell=` or calls `os.system` | Shell execution attempted. | Use `subprocess.run(["cmd", "arg"])` with an argument list. |
| `run_cmd starts unexpected program '...'` | Subprocess executable not in whitelist. | `ALLOWED_PROGRAMS` is `nvidia-smi`, `sysctl`, `--list-devices`, `llama-server`, `llama-bench`. |
| `talks to <host>` | URL points to an unwhitelisted domain. | Allowed hosts are `huggingface.co`, `github.com`, `api.github.com`, `127.0.0.1`. |
| `urlopen(...) passes data=` | Outgoing request body attempted. | Only GET requests are permitted; remove `data=`. |
| `personal file check` | References sensitive home files (`.ssh`, `.aws`, etc.). | Remove sensitive file probes. |
| `unexpected deletes` | Prohibited file removal in `model_setup.py`. | Only `local_models.py` deletes inside `models/`, and `llama_install.py` cleans `self.staging`. |
| `very long line` | Line exceeded 200 characters. | Wrap lines under 120–140 characters. |

### Step 3: Verify Clean Test Status
Confirm all `TestSourceAudit` cases pass (`18` tests covering stdlib imports, dynamic code/shell, subprocesses, allowed hosts, personal file reads, obfuscation, and per-module write/network boundaries for `model_setup.py`, `hardware.py`, `hf_radar.py`, `chat_server.py`, `llama_install.py`, `local_models.py`, `compare.py`, `clients.py`, `router.py`, and `gguf.py`).
