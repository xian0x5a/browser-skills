"""Silent administrative operations for Surf's dedicated browser profile."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from . import config, runtime
from .config import CookieSourceConfig
from .constants import PATCHRIGHT_BROWSER_FAMILY
from .cookie_import import UNSUPPORTED_PLATFORM_MESSAGE, CookieImportResult, supports_live_cookie_import
from .errors import BridgeToolError, ErrorCode, SurfAgentError
from .runtime import SurfAgent


@dataclass(frozen=True)
class ProfileInfo:
    profile_dir: Path
    bridge_port: int
    app_id: str


@dataclass(frozen=True)
class ThreadInfo:
    name: str
    page_id: int | None
    url: str | None
    title: str | None


def _check_status(status: int | None, operation: str) -> None:
    if status not in (None, 0):
        raise SurfAgentError(f"{operation} failed: backend returned status {status}")


class Browser:
    """Configure Surf without creating a window; actions create runtime on demand."""

    def setup(self) -> None:
        """Validate prerequisites; installation remains an explicit human action."""
        if not runtime.python_module_available("patchright"):
            raise SurfAgentError("install surf-agent with the patchright extra")
        if not (os.environ.get("SURF_AGENT_CHROME_BIN") or runtime.find_chrome_bin()):
            raise SurfAgentError("install Google Chrome or set SURF_AGENT_CHROME_BIN")

    def profile(self) -> ProfileInfo:
        agent = SurfAgent()
        return ProfileInfo(
            agent.patchright_profile_dir,
            agent.patchright_port,
            agent.patchright_app_id,
        )

    def open_profile(self, url: str = "about:blank") -> None:
        _check_status(SurfAgent().profile_open(url), "profile open")

    def cookie_source(self) -> CookieSourceConfig | None:
        return config.get_cookie_source(path=runtime.config_file())

    def set_cookie_source(
        self,
        source: str,
        profile: str,
        *,
        domains: Sequence[str] = (),
        all_domains: bool = False,
        exclude_domains: Sequence[str] = (),
        exclude_google: bool = True,
    ) -> CookieSourceConfig:
        if all_domains == bool(domains):
            raise SurfAgentError("provide domains or all_domains, exclusively")
        if not supports_live_cookie_import():
            raise SurfAgentError(UNSUPPORTED_PLATFORM_MESSAGE)
        exclusions = {"exclude_domains": exclude_domains, "exclude_google": exclude_google}
        scope = (
            config.CookieScope.all(**exclusions)
            if all_domains
            else config.CookieScope.from_domains(domains, **exclusions)
        )
        value = config.resolve_cookie_source(
            source=source, profile=profile, scope=scope
        )
        if value.family != PATCHRIGHT_BROWSER_FAMILY:
            raise SurfAgentError(
                "cookie source browser family does not match the Surf destination browser"
            )
        config.set_cookie_source(value, path=runtime.config_file())
        return value

    def reset_cookie_source(self) -> None:
        config.reset_cookie_source(path=runtime.config_file())

    def import_cookies(self) -> CookieImportResult:
        if self.cookie_source() is None:
            raise SurfAgentError(
                "no cookie source is configured; call Browser.set_cookie_source first"
            )
        return SurfAgent().force_cookie_import()

    def import_cookies_for(self, domain: str) -> CookieImportResult:
        """Add one consented domain to the cookie scope, then restart the profile and import.

        Import needs an inactive profile, so this stops the browser, but only when that
        closes nothing: it refuses, changing nothing, while a thread, a tab in Surf's
        window or a call is open (issue #86).
        """
        # Checked before the browser is touched, and again under the lock, where another
        # import may have changed the scope meanwhile.
        _, requested_domain = self._source_allowing(domain)
        agent = SurfAgent()
        # Held until the import is done, so a call that starts the browser again waits
        # for the import and then starts with its cookies.
        with agent.lifecycle.locked():
            try:
                agent.browser_backend.bridge_stop_if_idle()
            except BridgeToolError as exc:
                if exc.code != ErrorCode.BROWSER_IN_USE:
                    raise
                raise SurfAgentError(
                    f"close every thread, and every tab in Surf's window, before importing cookies: {exc.detail}",
                    code=ErrorCode.BROWSER_IN_USE,
                ) from exc
            source, _ = self._source_allowing(domain)
            config_path = runtime.config_file()
            saved_config = config_path.read_text(encoding="utf-8")
            written_config = None
            if not source.scope.all_domains:
                # A stored allowlist may predate an exclusion that now covers some of
                # its entries (e.g. google.com); those import nothing, and re-saving
                # them would be rejected, so they are dropped here.
                kept_domains = [d for d in source.scope.domains if not source.scope.excludes(d)]
                self.set_cookie_source(
                    str(source.root),
                    source.profile,
                    domains=[*kept_domains, requested_domain],
                    exclude_domains=source.scope.exclude_domains,
                    exclude_google=source.scope.exclude_google,
                )
                written_config = config_path.read_text(encoding="utf-8")
            try:
                # Through a new agent, which reads the scope just written and re-enters the lock.
                return self.import_cookies()
            except BaseException:
                # A failed import, as when an open_profile() window holds Surf's profile,
                # leaves the scope as it found it, unless someone changed it since: setting
                # or resetting the cookie source takes no lifecycle lock.
                if written_config is not None and config_path.read_text(encoding="utf-8") == written_config:
                    config.write_config_text(config_path, saved_config)
                raise

    def _source_allowing(self, domain: str) -> tuple[CookieSourceConfig, str]:
        """The configured cookie source and domain normalized, once the scope's exclusions allow it."""
        source = self.cookie_source()
        if source is None:
            raise SurfAgentError(
                "no cookie source is configured; ask the user for their Chrome profile, then call Browser.set_cookie_source"
            )
        (requested_domain,) = config.normalize_domains([domain])
        source.scope.require_not_excluded([requested_domain])
        return source, requested_domain

    def stop_bridge(self) -> None:
        _check_status(SurfAgent().browser_backend.bridge_stop(), "bridge stop")

    def close_matching(self, pattern: str) -> None:
        _check_status(
            SurfAgent().browser_backend.close_matching(pattern), "close matching"
        )

    def threads(self) -> list[ThreadInfo]:
        return [
            ThreadInfo(
                item["thread"], item.get("page_id"), item.get("url"), item.get("title")
            )
            for item in SurfAgent().browser_backend.list_threads()
        ]
