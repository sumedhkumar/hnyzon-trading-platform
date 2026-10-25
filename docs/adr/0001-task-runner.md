# ADR 0001: Python task runner instead of `make`

* Status: accepted (user-confirmed)
* Context: the target Windows machine has no GNU make, and the module prompts say `make ci`.
* Decision: `scripts/dev.py <target>` is the single implementation (works on Windows, Linux, CI via
  `uv run`). A thin `Makefile` delegates to it so `make ci` still works where make exists.
* Consequences: prompts' `make X` == `uv run python scripts/dev.py X`. Targets: `install, lint,
  typecheck, imports, test, test-pg, docs, migrate, up, down, ci`. The venv lives outside OneDrive
  (`~/.venvs/hnyzon`) to avoid sync churn; `dev.py` sets `UV_PROJECT_ENVIRONMENT` automatically.
