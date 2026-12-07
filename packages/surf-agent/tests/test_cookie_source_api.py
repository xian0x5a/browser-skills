from __future__ import annotations

import contextlib
import io
import json
import threading
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from surf_agent.config import CookieSourceConfig
from surf_agent import Browser, SurfAgentError
from surf_agent.errors import BridgeToolError, ErrorCode


def make_source(root: Path) -> None:
    (root / "Default").mkdir(parents=True)


def test_cookie_source_commands_do_not_construct_browser_and_preserve_other_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.json"
    source = tmp_path / "google-chrome"
    make_source(source)
    config.write_text(json.dumps({"unknown": 1}))
    monkeypatch.setattr("surf_agent.runtime.config_file", lambda: config)
    monkeypatch.setenv("SURF_AGENT_CHROME_BIN", "google-chrome")

    class MustNotConstruct:
        def __init__(self, **_kwargs: object) -> None:
            raise AssertionError("browser constructed")

    monkeypatch.setattr("surf_agent.browser.SurfAgent", MustNotConstruct)
    Browser().set_cookie_source(
        str(source), "Default", domains=["Example.com", "example.com"]
    )
    stored = json.loads(config.read_text())
    assert stored["unknown"] == 1
    assert stored["cookie_source"]["scope"]["domains"] == ["example.com"]

    out = io.StringIO()
    with redirect_stdout(out):
        assert Browser().cookie_source() is not None
    assert "secret" not in out.getvalue()
    Browser().reset_cookie_source()
    assert json.loads(config.read_text()) == {"unknown": 1}


@pytest.mark.parametrize("domains,all_domains", [((), False), (("example.com",), True)])
def test_cookie_source_set_requires_exactly_one_scope_form(domains, all_domains):
    with pytest.raises(SurfAgentError):
        Browser().set_cookie_source(
            "/tmp/x", "Default", domains=domains, all_domains=all_domains
        )


def test_import_requires_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.json"
    monkeypatch.setattr("surf_agent.runtime.config_file", lambda: config)
    with pytest.raises(SurfAgentError, match="no cookie source"):
        Browser().import_cookies()


def test_cookie_source_set_rejects_source_family_that_cannot_match_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.json"
    # Patchright's destination is always Chrome, so a Chromium source cannot match.
    source = tmp_path / "chromium"
    make_source(source)
    monkeypatch.setattr("surf_agent.runtime.config_file", lambda: config)

    with pytest.raises(SurfAgentError, match="family"):
        Browser().set_cookie_source(str(source), "Default", domains=["example.com"])
    assert not config.exists()


def test_explicit_import_delegates_to_agent_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "cookie_source": {
                    "root": str(tmp_path / "google-chrome"),
                    "profile": "Default",
                    "family": "chrome",
                    "scope": {"all_domains": False, "domains": ["example.com"]},
                }
            }
        )
    )
    monkeypatch.setattr("surf_agent.runtime.config_file", lambda: config)

    class Agent:
        def __init__(self) -> None:
            self.force_calls = 0

        def force_cookie_import(self):
            from surf_agent.cookie_import import CookieImportResult

            self.force_calls += 1
            return CookieImportResult(
                imported_rows=3,
                destination=tmp_path / "destination" / "Default" / "Cookies",
            )

    agent = Agent()
    monkeypatch.setattr("surf_agent.browser.SurfAgent", lambda: agent)
    assert Browser().import_cookies().imported_rows == 3
    assert agent.force_calls == 1


def configure_domain_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, all_domains: bool = False, **exclusions: object) -> Path:
    config = tmp_path / "config.json"
    source = tmp_path / "google-chrome"
    make_source(source)
    scope = {"all_domains": True, "domains": []} if all_domains else {"all_domains": False, "domains": ["example.com"]}
    scope.update(exclusions)
    config.write_text(
        json.dumps(
            {
                "cookie_source": {
                    "root": str(source),
                    "profile": "Default",
                    "family": "chrome",
                    "scope": scope,
                }
            }
        )
    )
    monkeypatch.setattr("surf_agent.runtime.config_file", lambda: config)
    monkeypatch.setenv("SURF_AGENT_CHROME_BIN", "google-chrome")
    return config


class DomainImportAgent:
    """Records the order of lock, stop-if-idle, import and unlock.

    refusal: the detail bridge_stop_if_idle() refuses with (code browser_in_use), as when the bridge finds something open.
    stop_error: any other error bridge_stop_if_idle() fails with, as from a bridge running an older runtime.
    import_error: what force_cookie_import() fails with, after the browser stopped.
    scope_file: read at the moment of each event, to show what was on disk then.
    stop_gate: called inside bridge_stop_if_idle(), under the lifecycle lock.
    The lifecycle lock is a real lock, held between "lock" and "unlock".
    """

    def __init__(
        self,
        refusal: str | None = None,
        scope_file: Path | None = None,
        *,
        stop_error: BridgeToolError | None = None,
        import_error: SurfAgentError | None = None,
        stop_gate=None,
    ) -> None:
        self.events: list[str] = []
        self.lock_attempts = 0
        self.import_error = import_error
        lock = threading.RLock()
        self.scope_at: dict[str, list[str]] = {}
        agent = self

        def record(event: str) -> None:
            agent.events.append(event)
            if scope_file is not None:
                scope = json.loads(scope_file.read_text())["cookie_source"]["scope"]
                agent.scope_at[event] = scope["domains"]

        class Lifecycle:
            @contextlib.contextmanager
            def locked(self):
                agent.lock_attempts += 1
                with lock:
                    record("lock")
                    try:
                        yield
                    finally:
                        record("unlock")

        class Backend:
            def bridge_stop_if_idle(self) -> None:
                record("stop-if-idle")
                if stop_gate is not None:
                    stop_gate()
                if stop_error is not None:
                    raise stop_error
                if refusal is not None:
                    raise BridgeToolError(
                        backend_label="Patchright", tool_name="stop-if-idle", detail=refusal, code=ErrorCode.BROWSER_IN_USE
                    )

            def bridge_stop(self) -> int:
                raise AssertionError("import_cookies_for must not force-stop the bridge")

            def list_threads(self) -> list[dict[str, object]]:
                raise AssertionError("import_cookies_for must leave the thread check to the bridge")

        self.lifecycle = Lifecycle()
        self.browser_backend = Backend()
        self._record = record

    def force_cookie_import(self):
        from surf_agent.cookie_import import CookieImportResult

        self._record("import")
        if self.import_error is not None:
            raise self.import_error
        return CookieImportResult(imported_rows=2, destination=Path("/dest/Cookies"))


def test_import_cookies_for_adds_domain_then_restarts_and_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = configure_domain_scope(tmp_path, monkeypatch)
    agent = DomainImportAgent(scope_file=config)
    monkeypatch.setattr("surf_agent.browser.SurfAgent", lambda **_kwargs: agent)

    result = Browser().import_cookies_for("GitHub.com")

    assert result.imported_rows == 2
    # The browser stops first, the scope is written only then, and the lock covers all of it.
    assert agent.events == ["lock", "stop-if-idle", "import", "unlock"]
    assert agent.scope_at["stop-if-idle"] == ["example.com"]
    assert agent.scope_at["import"] == ["example.com", "github.com"]
    assert json.loads(config.read_text())["cookie_source"]["scope"]["domains"] == ["example.com", "github.com"]


def test_import_cookies_for_refused_stop_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = configure_domain_scope(tmp_path, monkeypatch)
    before = config.read_bytes()
    agent = DomainImportAgent(refusal="threads open: other-task; 2 other tabs open")
    monkeypatch.setattr("surf_agent.browser.SurfAgent", lambda **_kwargs: agent)

    with pytest.raises(SurfAgentError, match="other-task.*2 other tabs") as refusal:
        Browser().import_cookies_for("github.com")

    assert "before importing cookies" in str(refusal.value)
    assert refusal.value.code == ErrorCode.BROWSER_IN_USE
    assert agent.events == ["lock", "stop-if-idle", "unlock"]
    assert config.read_bytes() == before


def test_import_cookies_for_failed_import_leaves_the_scope_unextended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = configure_domain_scope(tmp_path, monkeypatch)
    before = config.read_bytes()
    failure = SurfAgentError("Surf's profile is still in use")
    agent = DomainImportAgent(import_error=failure)
    monkeypatch.setattr("surf_agent.browser.SurfAgent", lambda **_kwargs: agent)

    with pytest.raises(SurfAgentError) as raised:
        Browser().import_cookies_for("github.com")

    assert raised.value is failure
    # A scope naming a domain nothing imported would be imported by the next unrelated start.
    assert config.read_bytes() == before


def test_concurrent_import_cookies_for_calls_both_land_in_the_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = configure_domain_scope(tmp_path, monkeypatch)
    second_at_lock = threading.Event()
    gate_entered = threading.Event()
    agent: DomainImportAgent

    def hold_until_second_call_reaches_the_lock() -> None:
        gate_entered.set()
        # The first call holds the lock here; the second must have read its config before
        # the first writes, unless reading waits for the lock.
        assert second_at_lock.wait(timeout=5), "the second call never reached the lifecycle lock"
        # Time for a second call that read the config before the lock to go on to wait for it.
        threading.Event().wait(0.3)

    agent = DomainImportAgent(stop_gate=hold_until_second_call_reaches_the_lock)
    original_locked = agent.lifecycle.locked

    @contextlib.contextmanager
    def locked_signalling_arrivals():
        if gate_entered.is_set():
            second_at_lock.set()
        with original_locked():
            yield

    agent.lifecycle.locked = locked_signalling_arrivals
    monkeypatch.setattr("surf_agent.browser.SurfAgent", lambda **_kwargs: agent)
    errors: list[BaseException] = []

    def call(domain: str) -> None:
        try:
            Browser().import_cookies_for(domain)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    first = threading.Thread(target=call, args=("github.com",), daemon=True)
    first.start()
    assert gate_entered.wait(timeout=5)
    second = threading.Thread(target=call, args=("gitlab.com",), daemon=True)
    second.start()
    first.join(timeout=10)
    second.join(timeout=10)

    assert errors == []
    domains = json.loads(config.read_text())["cookie_source"]["scope"]["domains"]
    assert domains == ["example.com", "github.com", "gitlab.com"]


def test_import_cookies_for_other_bridge_failure_propagates_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = configure_domain_scope(tmp_path, monkeypatch)
    before = config.read_bytes()
    failure = BridgeToolError(
        backend_label="Patchright", tool_name="stop-if-idle", detail="unsupported Patchright command: stop-if-idle"
    )
    agent = DomainImportAgent(stop_error=failure)
    monkeypatch.setattr("surf_agent.browser.SurfAgent", lambda **_kwargs: agent)

    with pytest.raises(BridgeToolError) as raised:
        Browser().import_cookies_for("github.com")

    assert raised.value is failure
    assert "before importing cookies" not in str(raised.value)
    assert config.read_bytes() == before


def test_import_cookies_for_keeps_all_domain_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = configure_domain_scope(tmp_path, monkeypatch, all_domains=True)
    agent = DomainImportAgent()
    monkeypatch.setattr("surf_agent.browser.SurfAgent", lambda **_kwargs: agent)

    Browser().import_cookies_for("github.com")

    assert json.loads(config.read_text())["cookie_source"]["scope"] == {"all_domains": True, "domains": []}
    assert agent.events == ["lock", "stop-if-idle", "import", "unlock"]


def test_import_cookies_for_requires_configured_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("surf_agent.runtime.config_file", lambda: tmp_path / "config.json")

    with pytest.raises(SurfAgentError, match="set_cookie_source"):
        Browser().import_cookies_for("github.com")


@pytest.mark.parametrize(
    "stored_scope",
    [
        {"all_domains": True, "domains": []},
        # A pre-feature allowlist naming Google must still load: raising here would break every Surf action.
        {"all_domains": False, "domains": ["github.com", "google.com"]},
    ],
)
def test_legacy_stored_scope_loads_with_google_exclusion_on(stored_scope: dict) -> None:
    legacy = {"root": "/src", "profile": "Default", "family": "chrome", "scope": stored_scope}

    scope = CookieSourceConfig.from_json(legacy).scope

    assert scope.exclude_google is True
    assert scope.exclude_domains == ()
    assert not scope.includes(".google.com")
    assert scope.includes(".github.com")


def test_set_cookie_source_persists_exclusions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config.json"
    source = tmp_path / "google-chrome"
    make_source(source)
    monkeypatch.setattr("surf_agent.runtime.config_file", lambda: config)
    monkeypatch.setenv("SURF_AGENT_CHROME_BIN", "google-chrome")

    Browser().set_cookie_source(str(source), "Default", all_domains=True, exclude_domains=["Bank.com"], exclude_google=False)

    scope = json.loads(config.read_text())["cookie_source"]["scope"]
    assert scope["exclude_domains"] == ["bank.com"]
    assert scope["exclude_google"] is False


@pytest.mark.parametrize("all_domains", [False, True])
def test_import_cookies_for_refuses_excluded_domain_before_touching_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, all_domains: bool
) -> None:
    config = configure_domain_scope(tmp_path, monkeypatch, all_domains=all_domains, exclude_domains=["bank.com"])
    before = config.read_text()

    def must_not_construct(**_kwargs: object) -> None:
        raise AssertionError("agent constructed")

    monkeypatch.setattr("surf_agent.browser.SurfAgent", must_not_construct)

    for domain in ("Accounts.Bank.com", "Accounts.Google.com"):
        with pytest.raises(SurfAgentError):
            Browser().import_cookies_for(domain)
    assert config.read_text() == before


def test_import_cookies_for_keeps_exclusions_when_extending_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = configure_domain_scope(tmp_path, monkeypatch, exclude_domains=["bank.com"], exclude_google=True)
    agent = DomainImportAgent()
    monkeypatch.setattr("surf_agent.browser.SurfAgent", lambda **_kwargs: agent)

    Browser().import_cookies_for("github.com")

    scope = json.loads(config.read_text())["cookie_source"]["scope"]
    assert scope["domains"] == ["example.com", "github.com"]
    assert scope["exclude_domains"] == ["bank.com"]
    assert scope["exclude_google"] is True


def test_import_cookies_for_resaves_legacy_google_allowlist_without_excluded_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = configure_domain_scope(tmp_path, monkeypatch, domains=["github.com", "google.com"])
    agent = DomainImportAgent()
    monkeypatch.setattr("surf_agent.browser.SurfAgent", lambda **_kwargs: agent)

    Browser().import_cookies_for("example.org")

    scope = json.loads(config.read_text())["cookie_source"]["scope"]
    assert scope["domains"] == ["example.org", "github.com"]
