"""Isolated execution of user-supplied rule code (FR-M11-11).

The default ``RuleSandbox`` already runs a rule in its own interpreter with CPU, memory and wall-clock limits, an audit hook and a
clean environment. For a shared (multi-tenant) deployment that is not enough on its own: a kernel or interpreter escape would land in the
API's own host. ``ContainerRuleSandbox`` runs the same worker, speaking the same stdin/stdout protocol, inside a throw-away container
with no network, a read-only file system, no capabilities, a process limit and a non-root user - one container per evaluation, nothing
shared between tenants. The Windows MT5 terminal workers follow the same seam (``docs/mt5-saas-design.md``).

``launcher`` is the command that starts a container (``docker``; ``podman`` works too). Without one installed the sandbox reports a
clear error and the rule is simply not run - it never falls back to the host process silently.
"""

from __future__ import annotations

import shutil
from collections.abc import Sequence

from app.core.config import Settings
from app.core.models import MarketSnapshot
from app.rules.sandbox import RuleSandbox, SandboxResult, _clean_env

DEFAULT_IMAGE = "hnyzon-rule-worker:latest"
IN_CONTAINER_WORKER = "/app/rule_worker.py"


class ContainerRuleSandbox(RuleSandbox):
    def __init__(
        self,
        image: str = DEFAULT_IMAGE,
        *,
        launcher: Sequence[str] = ("docker",),
        timeout_seconds: float = 6.0,
        cpu_seconds: int = 2,
        memory_mb: int = 256,
        require_launcher: bool = True,
    ) -> None:
        super().__init__(
            timeout_seconds=timeout_seconds, cpu_seconds=cpu_seconds, memory_mb=memory_mb
        )
        self._image, self._launcher, self._require = image, tuple(launcher), require_launcher

    def container_flags(self) -> list[str]:
        return [
            "run", "--rm", "-i",
            "--network", "none",  # a rule cannot call out
            "--read-only", "--tmpfs", "/tmp:size=16m,noexec,nosuid",  # noqa: S108 - inside the throw-away container
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "64", "--memory", f"{self._mem}m", "--memory-swap", f"{self._mem}m", "--cpus", "0.5",
            "--user", "65534:65534",
        ]  # fmt: skip

    def _command(self) -> tuple[list[str], dict[str, str]]:
        argv = [
            *self._launcher,
            *self.container_flags(),
            self._image,
            "python",
            "-I",
            IN_CONTAINER_WORKER,
        ]
        return argv, _clean_env()

    async def _execute(self, source: str, snapshot: MarketSnapshot) -> SandboxResult:
        if self._require and shutil.which(self._launcher[0]) is None:
            return SandboxResult(
                None,
                error=f"isolated execution needs '{self._launcher[0]}' on this host; the rule was not run",
            )
        return await super()._execute(source, snapshot)


def build_sandbox(settings: Settings) -> RuleSandbox:
    """The sandbox the settings ask for. Container isolation never silently degrades to the host process."""
    if settings.rule_isolation == "container":
        return ContainerRuleSandbox(settings.rule_worker_image)
    return RuleSandbox()
