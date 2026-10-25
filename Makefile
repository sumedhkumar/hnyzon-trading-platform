# Thin wrapper for Linux/CI. On Windows run: uv run python scripts/dev.py <target>
PY ?= uv run python scripts/dev.py
.PHONY: install lint typecheck test test-pg ci migrate up down docs
install lint typecheck test test-pg ci migrate up down docs:
	$(PY) $@
