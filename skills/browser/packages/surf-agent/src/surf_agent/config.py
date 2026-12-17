from __future__ import annotations

import ipaddress
import json
import os
import stat
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import idna
import tldextract

from .errors import SurfAgentError

# Use tldextract's packaged Public Suffix List snapshot.  Disabling network fetches
# keeps command behavior deterministic and avoids exposing configured domains.
PUBLIC_SUFFIX_LIST = tldextract.TLDExtract(suffix_list_urls=())


# Google's web sign-in is one server-side session shared by every Google site.
# Copying its cookies into a second Chrome forks that session, and the source
# browser was observed to be signed out right after Surf started (likely the
# copy's account reconciliation or token rotation changing the shared session).
# Google sign-in cookies live on google.<suffix> (google.com, google.ca,
# google.co.uk, ...) and youtube.com.
_GOOGLE_SESSION_LABEL = "google"
_GOOGLE_SESSION_DOMAINS = ("youtube.com",)


@dataclass(frozen=True)
class CookieScope:
    domains: tuple[str, ...] = ()
    all_domains: bool = False
    exclude_domains: tuple[str, ...] = ()
    exclude_google: bool = True

    def require_not_excluded(self, domains: Iterable[str]) -> None:
        """Reject requested domains the exclusions cover in full, which would import nothing.

        Only for domains being requested now: a stored allowlist that names a
        Google domain from before the exclusion must still load, and imports
        nothing there.
        """
        covered = [domain for domain in domains if self.excludes(domain)]
        if not covered:
            return
        hint = (
            "; Google sign-in cookies are excluded by default because importing them signs the source browser out of Google,"
            " pass exclude_google=False only with the user's consent to that"
            if self.exclude_google and any(is_google_session_host(domain) for domain in covered)
            else ""
        )
        raise SurfAgentError(f"cookie domains are excluded from the scope: {', '.join(covered)}{hint}", exit_code=2)

    @classmethod
    def from_domains(cls, values: Iterable[str], *, exclude_domains: Iterable[str] = (), exclude_google: bool = True) -> "CookieScope":
        domains = normalize_domains(values)
        if not domains:
            raise SurfAgentError("cookie source requires domains or all_domains", exit_code=2)
        scope = cls(domains=domains, exclude_domains=normalize_domains(exclude_domains), exclude_google=exclude_google)
        scope.require_not_excluded(domains)
        return scope

    @classmethod
    def all(cls, *, exclude_domains: Iterable[str] = (), exclude_google: bool = True) -> "CookieScope":
        return cls(all_domains=True, exclude_domains=normalize_domains(exclude_domains), exclude_google=exclude_google)

    def includes(self, host: str) -> bool:
        """Whether a cookie for `host` (a Chrome host_key) may be imported."""
        host = normalize_host(host)
        allowed = self.all_domains or any(_within(host, domain) for domain in self.domains)
        return allowed and not self.excludes(host)

    def excludes(self, host: str) -> bool:
        host = normalize_host(host)
        return any(_within(host, domain) for domain in self.exclude_domains) or (self.exclude_google and is_google_session_host(host))

    def to_json(self) -> dict[str, Any]:
        return {
            "all_domains": self.all_domains,
            "domains": list(self.domains),
            "exclude_domains": list(self.exclude_domains),
            "exclude_google": self.exclude_google,
        }

    @classmethod
    def from_json(cls, value: Any) -> "CookieScope":
        if not isinstance(value, dict):
            raise SurfAgentError("cookie source scope must be an object")
        all_domains = value.get("all_domains") is True
        domains = _domain_list(value, "domains")
        if all_domains == bool(domains):
            raise SurfAgentError("cookie source scope must contain exactly one of domains or all-domains")
        exclude_google = value.get("exclude_google", True)
        if not isinstance(exclude_google, bool):
            raise SurfAgentError("cookie source exclude_google must be true or false")
        return cls(domains=domains, all_domains=all_domains, exclude_domains=_domain_list(value, "exclude_domains"), exclude_google=exclude_google)


def _domain_list(value: dict[str, Any], key: str) -> tuple[str, ...]:
    items = value.get(key, [])
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        raise SurfAgentError(f"cookie source {key} must be a list of strings")
    return normalize_domains(items)


def normalize_host(host_key: str) -> str:
    return host_key.lstrip(".").lower().rstrip(".")


def ascii_host(host: str) -> str:
    """host with each non-ASCII label in its punycode (xn--) form, as Chrome sends it."""
    return ".".join(label if label.isascii() else "xn--" + label.encode("punycode").decode("ascii") for label in host.split("."))


def _within(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


@lru_cache(maxsize=4096)
def is_google_session_host(host: str) -> bool:
    """Whether `host` is google.<public suffix>, youtube.com, or a subdomain of either."""
    host = normalize_host(host)
    # ICANN suffixes only (tldextract's default), so a private-suffix site such as
    # google.blogspot.com stays an ordinary third-party host.
    return PUBLIC_SUFFIX_LIST(host).domain == _GOOGLE_SESSION_LABEL or any(_within(host, domain) for domain in _GOOGLE_SESSION_DOMAINS)


@dataclass(frozen=True)
class CookieSourceConfig:
    root: Path
    profile: str
    family: str
    scope: CookieScope

    def to_json(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "profile": self.profile,
            "family": self.family,
            "scope": self.scope.to_json(),
        }

    @classmethod
    def from_json(cls, value: Any) -> "CookieSourceConfig":
        if not isinstance(value, dict):
            raise SurfAgentError("cookie source configuration must be an object")
        root = value.get("root")
        profile = value.get("profile")
        family = value.get("family")
        if not isinstance(root, str) or not isinstance(profile, str) or not isinstance(family, str):
            raise SurfAgentError("cookie source configuration is incomplete")
        return cls(root=Path(root), profile=validate_profile_name(profile), family=validate_browser_family(family), scope=CookieScope.from_json(value.get("scope")))


def validate_browser_family(value: str) -> str:
    family = value.strip().lower()
    if family not in {"chrome", "chromium", "brave", "edge"}:
        raise SurfAgentError("could not prove the cookie source browser family")
    return family


def normalize_domains(values: Iterable[str]) -> tuple[str, ...]:
    normalized: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            raise SurfAgentError("domain must be a domain name", exit_code=2)
        try:
            # Chrome's host form, which keys its cookies: UTS 46 mapping without transitional
            # processing, then punycode. Python's own IDNA 2003 codec turned faß.de into
            # fass.de, another site (issue #69). The mapping also lowercases, and must: str.lower()
            # makes a final capital sigma ς, where UTS 46 makes σ. Only the mapping, as
            # Chrome checks neither hyphens nor IDNA 2008 validity: idna.encode() rejects
            # hosts such as qa--site.netlify.app and 😀.ws.
            value = idna.uts46_remap(raw.strip(), std3_rules=False, transitional=False).removeprefix(".")
        except UnicodeError as exc:
            raise SurfAgentError(f"invalid cookie domain: {raw!r}", exit_code=2) from exc
        if not value or any(marker in value for marker in (":", "/", "*", "@")) or "://" in raw:
            raise SurfAgentError(f"invalid cookie domain: {raw!r}", exit_code=2)
        ascii_value = ascii_host(value)
        try:
            ipaddress.ip_address(ascii_value)
        except ValueError:
            pass
        else:
            raise SurfAgentError(f"cookie domain must not be an IP address or public suffix: {raw!r}", exit_code=2)
        if any(not label or len(label) > 63 or not all(ch.isalnum() or ch == "-" for ch in label) or label.startswith("-") or label.endswith("-") for label in ascii_value.split(".")):
            raise SurfAgentError(f"invalid cookie domain: {raw!r}", exit_code=2)
        extracted = PUBLIC_SUFFIX_LIST(ascii_value)
        if not extracted.domain or not extracted.suffix:
            raise SurfAgentError(f"cookie domain must not be an IP address or public suffix: {raw!r}", exit_code=2)
        normalized.add(ascii_value)
    return tuple(sorted(normalized))


def validate_profile_name(value: str) -> str:
    profile = value.strip()
    if not profile or profile in {".", ".."} or Path(profile).name != profile:
        raise SurfAgentError("profile must be one profile directory name", exit_code=2)
    return profile


def detect_browser_family(root: Path) -> str:
    parts = {part.lower() for part in root.parts}
    name = root.name.lower()
    # macOS keeps Chrome's user data in ~/Library/Application Support/Google/Chrome.
    if "google-chrome" in parts or name in {"google-chrome", "google-chrome-beta", "google-chrome-unstable"} or (name == "chrome" and root.parent.name.lower() == "google"):
        return "chrome"
    if "bravesoftware" in parts or "brave-browser" in parts or "brave" in name:
        return "brave"
    if "microsoft-edge" in parts or "edge" in name:
        return "edge"
    if "chromium" in parts or name == "chromium":
        return "chromium"
    raise SurfAgentError(f"could not prove Chrome-family browser for cookie source {root}")


def resolve_cookie_source(*, source: str | Path, profile: str, scope: CookieScope) -> CookieSourceConfig:
    root_input = Path(source).expanduser()
    try:
        root_stat = root_input.lstat()
        if stat.S_ISLNK(root_stat.st_mode):
            raise SurfAgentError("cookie source root must not be a symlink")
        root = root_input.resolve(strict=True)
    except SurfAgentError:
        raise
    except OSError as exc:
        raise SurfAgentError(f"could not resolve cookie source {root_input}: {exc}") from exc
    if not root.is_dir():
        raise SurfAgentError("cookie source must be a browser user-data directory")
    profile_name = validate_profile_name(profile)
    profile_path = root / profile_name
    try:
        profile_stat = profile_path.lstat()
        resolved_profile = profile_path.resolve(strict=True)
    except OSError as exc:
        raise SurfAgentError(f"could not resolve cookie source profile {profile_name}: {exc}") from exc
    if stat.S_ISLNK(profile_stat.st_mode) or not resolved_profile.is_dir() or resolved_profile.parent != root:
        raise SurfAgentError("cookie source profile must be a non-symlink child of the source root")
    return CookieSourceConfig(root=root, profile=profile_name, family=detect_browser_family(root), scope=scope)


def load_config(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise SurfAgentError(f"could not read surf-agent config {path}: {exc}", exit_code=2) from exc
    if not isinstance(data, dict):
        raise SurfAgentError(f"surf-agent config {path} must contain a JSON object", exit_code=2)
    return data


def write_config(path: Path, config: dict[str, Any]) -> None:
    if not isinstance(config, dict):
        raise SurfAgentError("surf-agent config must contain a JSON object", exit_code=2)
    write_config_text(path, json.dumps(config, sort_keys=True) + "\n")


def write_config_text(path: Path, text: str) -> None:
    """Replace the config file with text at once, readable by the user only."""
    temp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temp_path = Path(temp_name)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
        os.chmod(path, 0o600)
        _fsync_directory(path.parent)
    except OSError as exc:
        raise SurfAgentError(f"could not write surf-agent config {path}: {exc}") from exc
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def get_cookie_source(*, path: Path) -> CookieSourceConfig | None:
    value = load_config(path).get("cookie_source")
    return CookieSourceConfig.from_json(value) if value is not None else None


def set_cookie_source(config: CookieSourceConfig, *, path: Path) -> None:
    document = load_config(path)
    document["cookie_source"] = config.to_json()
    write_config(path, document)


def reset_cookie_source(*, path: Path) -> None:
    document = load_config(path)
    document.pop("cookie_source", None)
    if document:
        write_config(path, document)
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
