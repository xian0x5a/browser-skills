from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path
from typing import Any, Callable

from ...constants import PATCHRIGHT_BACKEND
from ...errors import BridgeIdentityUnproven, BridgeToolError, SurfAgentError
from ...chrome_lifecycle import browser_executable_family
from ..local_bridge import LocalBridgeBackend, LocalBridgeClient, stable_local_page_id
from ..bridge_common import bridge_health_payload
from .constants import CONTEXT_RESTART_REQUIRED
from .last_session import forget_last_session
from .launch_args import profile_launch_args


class PatchrightBridgeClient(LocalBridgeClient):
    def __init__(self, *, timeout_s: float, port: int, profile_dir: Path, disk_cache_dir: Path | None = None) -> None:
        super().__init__(
            backend_label="Patchright",
            module_name="surf_agent.backends.patchright.bridge",
            timeout_s=timeout_s,
            port=port,
            profile_dir=profile_dir,
            bridge_args=("--disk-cache-dir", str(disk_cache_dir)) if disk_cache_dir else (),
            timeout_hint="; restart it with `Browser().stop_bridge()` if it stays wedged",
        )

    def _health_ok(self) -> bool:
        payload = self._health_payload()
        if payload is None:
            return False
        expected_identity = bridge_health_payload(PATCHRIGHT_BACKEND, self.profile_dir)
        if payload != expected_identity:
            raise BridgeIdentityUnproven(
                "Patchright bridge identity does not match the configured Surf profile"
            )
        return True

    def call_tool(self, name: str, args: dict[str, Any] | None = None, *, extra_timeout_s: float = 0.0) -> str:
        try:
            return super().call_tool(name, args, extra_timeout_s=extra_timeout_s)
        except BridgeToolError as exc:
            if exc.detail != CONTEXT_RESTART_REQUIRED:
                raise
        # The stale server still answers health briefly; wait so lifecycle preflight
        # starts a fresh bridge instead of replaying against the dead context.
        self._wait_until_stopped()
        # This sentinel is raised before the interrupted operation can complete.
        return super().call_tool(name, args, extra_timeout_s=extra_timeout_s)

    def call_tool_if_running(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        on_request_may_have_been_dispatched: Callable[[], None] | None = None,
    ) -> str | None:
        try:
            return super().call_tool_if_running(
                name, args, on_request_may_have_been_dispatched=on_request_may_have_been_dispatched
            )
        except BridgeToolError as exc:
            if exc.detail != CONTEXT_RESTART_REQUIRED:
                raise
        # A stopping bridge is no longer running: once it is gone, nothing it held is open.
        self._wait_until_stopped()
        return None


class PatchrightBackend(LocalBridgeBackend):
    name = PATCHRIGHT_BACKEND
    display_name = "Patchright"
    client_attr = "patchright_client"

    def __init__(self, agent: Any, *, client: PatchrightBridgeClient, welcome_url: Callable[[], str]) -> None:
        super().__init__(agent, client=client, welcome_url=welcome_url)

    def close_matching(self, pattern: str) -> int:
        pattern = pattern.strip()
        if not pattern:
            raise SurfAgentError("close-matching requires a thread glob pattern", exit_code=2)

        output = self.client.call_tool_if_running("close-matching", {"pattern": pattern})
        if output is None:
            return 0
        try:
            result = json.loads(output)
        except json.JSONDecodeError as exc:
            raise SurfAgentError("Patchright bridge close-matching returned invalid JSON") from exc
        if not isinstance(result, dict) or not isinstance(result.get("failed"), list):
            raise SurfAgentError("Patchright bridge close-matching returned invalid JSON")
        return 1 if result["failed"] else 0

    def profile_open(self, url: str, *, profile_dir: str, disk_cache_dir: Path | None, app_id: str) -> int:
        if browser_executable_family(self.agent.chrome_bin) != "chrome":
            raise SurfAgentError("Patchright profile open requires a provable Google Chrome executable")
        with self.agent._patchright_startup_guard():
            if self.client._health_ok():
                raise SurfAgentError("automated Surf Agent Patchright bridge is running; run `Browser().stop_bridge()` before `Browser().open_profile()`")
            if not self.agent.chrome_bin:
                raise SurfAgentError("could not find Chrome executable for profile open; set SURF_AGENT_CHROME_BIN")
            profile_path = Path(profile_dir)
            profile_path.mkdir(parents=True, exist_ok=True)
            forget_last_session(profile_path)
            command = [
                *shlex.split(self.agent.chrome_bin),
                *profile_launch_args(
                    [f"--class={app_id}", f"--user-data-dir={profile_path}", "--new-window", f"--name={app_id}"],
                    disk_cache_dir=disk_cache_dir,
                ),
                url,
            ]
            subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return 0

    def bridge_stop(self) -> int:
        self.client.stop()
        _runtime().stop_patchright_runtime(self.agent.patchright_profile_dir, port=self.agent.patchright_port)
        return 0

    def bridge_stop_if_idle(self) -> None:
        """Stop the bridge unless a thread, a tab or a call is open; BridgeToolError says which.

        Unlike bridge_stop(), kills nothing: a bridge that does not answer is reported.
        """
        if self.client.call_tool_if_running("stop-if-idle", {}) is not None:
            # The bridge answers once its browser stopped, then exits.
            self.client._wait_until_stopped()


def _runtime() -> Any:
    import surf_agent.runtime as runtime

    return runtime

stable_patchright_page_id = stable_local_page_id
