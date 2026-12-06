# Rules for working in this repo

All repository architecture, the 12 golden rules, and canonical commands live in [AGENTS.md](AGENTS.md). Read `AGENTS.md` and [tests/README.md](tests/README.md) first.

Quick reminder:
- Run tests via `python tests/run.py` (`--fast --quiet` for fast TDD, `--repeat 3`, `--as mac`, `--cov --min 85`).
- Follow `.claude/skills/test-first` (Red -> Green -> Refactor) and `.claude/skills/pre-push` before declaring work done.
