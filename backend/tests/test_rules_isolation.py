"""FR-M11-11: the container seam for user rule code speaks the same protocol, is built with no network/read-only/non-root, and never falls back silently."""

from __future__ import annotations

import sys
from pathlib import Path

from app.core.config import load_settings
from app.rules.isolation import DEFAULT_IMAGE, ContainerRuleSandbox, build_sandbox
from app.rules.sandbox import WORKER, RuleSandbox
from tests.test_rules_sandbox import snap

SOURCE_BUY = "def evaluate(snapshot):\n    return Signal('buy', 'always')\n"


def test_the_container_command_isolates_the_rule() -> None:
    sandbox = ContainerRuleSandbox("img:1", memory_mb=128)
    argv, env = sandbox._command()
    text = " ".join(argv)
    assert (
        argv[0] == "docker" and argv[-4:] == ["img:1", "python", "-I", "/app/rule_worker.py"][-4:]
    )
    for flag in (
        "--network none",
        "--read-only",
        "--cap-drop ALL",
        "no-new-privileges",
        "--pids-limit 64",
        "--memory 128m",
        "--user 65534:65534",
    ):
        assert flag in text
    assert "--rm" in argv and "-i" in argv
    assert not any(k in env for k in ("HNYZON_SECRET_KEY", "PATH", "ANTHROPIC_API_KEY"))


def test_the_settings_choose_the_sandbox() -> None:
    assert type(build_sandbox(load_settings())) is RuleSandbox
    chosen = build_sandbox(load_settings(rule_isolation="container", rule_worker_image="mine:2"))
    assert isinstance(chosen, ContainerRuleSandbox) and chosen._image == "mine:2" and DEFAULT_IMAGE


async def test_without_a_container_runtime_the_rule_is_not_run_at_all() -> None:
    sandbox = ContainerRuleSandbox(launcher=("definitely-not-installed-docker",))
    result = await sandbox._execute(SOURCE_BUY, snap([2000.0 + i for i in range(30)]))
    assert result.signal is None and "needs 'definitely-not-installed-docker'" in (
        result.error or ""
    )


async def test_the_container_sandbox_speaks_the_worker_protocol(tmp_path: Path) -> None:
    """A stand-in launcher ignores the docker flags and starts the worker directly: the stdin/stdout contract is what is under test."""
    launcher = tmp_path / "fake_docker.py"
    launcher.write_text(
        f"import runpy, sys\nsys.argv = [{str(WORKER)!r}]\nrunpy.run_path({str(WORKER)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    sandbox = ContainerRuleSandbox(
        launcher=(sys.executable, "-I", str(launcher)), require_launcher=False
    )
    result = await sandbox.run(SOURCE_BUY, snap([2000.0 + i for i in range(30)]))
    assert result.ok and result.signal is not None and result.signal.direction == "buy"
