# Cookie import setup and debugging

Read this for initial setup, missing login state, or cookie-import startup failures. Run Python through the [skill launcher](../SKILL.md).

## Consent and behavior

Live cookie import runs on Linux and macOS, is opt-in, and limited to explicitly allowed domains unless the user deliberately consents to all-domain exposure. Do not set, broaden, or reset access without user intent.

Before starting an inactive dedicated profile, Surf imports configured cookies only when the source fingerprint changed. There is no timed refresh. Imports upsert matching identities and skip source cookies that have already expired; destination-only cookies survive. Logging out in source Chrome therefore does not delete the corresponding Surf cookie, but same-named cookies a logged-out source still holds overwrite Surf's and can break a login made in Surf. Use one login source per site: a site the user logs in to inside Surf stays out of the import scope.

Session cookies, which a site sets without an expiry, as for a login without "remember me", are not imported: Surf's Chrome keeps cookies across its restarts, so a copy would outlive the session the user chose. Such a login has to happen inside Surf.

Inspect configuration without exposing cookie values:

```python
from surf_agent import Browser

print(Browser().cookie_source())
```

After consent, configure a scoped source:

```python
from surf_agent import Browser

browser = Browser()
browser.set_cookie_source(
    "/path/to/chrome-user-data",
    "Default",
    domains=["github.com"],
)
```

Use `all_domains=True` instead of `domains` only for explicit broader consent. The source path names Chrome's user-data directory; the second argument names its profile.

`exclude_domains=[...]` names domains whose cookies are never imported, including their subdomains, with either scope form. An allowlisted domain that an exclusion covers in full is rejected.

## Google sign-in is never imported by default

Every scope excludes Google's sign-in hosts: `google.<any suffix>` (google.com, google.ca, google.co.uk, ...) and `youtube.com`, with their subdomains. Importing them forks one Google session into two Chromes, and the source browser gets signed out of Google, on every Google site, right after Surf starts; YouTube reports "Your Google Account was signed out on a different tab". The likely cause is Surf's Chrome reconciling its own signed-in accounts against the copied cookies, or both browsers rotating the same session token. For Google in Surf, have the user sign in inside the Surf window instead ([human unblock](../SKILL.md#login-and-human-unblock)).

The exclusion applies to allowlists too, because an imported `google.com` forks the session exactly like an all-domain import. So `set_cookie_source(..., domains=["google.com"])` and `import_cookies_for("google.com")` fail rather than import nothing. Pass `exclude_google=False` only when the user accepts being signed out of Google in their normal Chrome.

Excluding a domain stops future imports only; cookies imported earlier stay in Surf. To clear Google cookies imported before, delete their rows from Surf's `Cookies` database (in `Default/` under `Browser().profile().profile_dir`) while Surf's Chrome is stopped. Do not sign out of Google inside Surf: the copied session is the source browser's, so signing out ends it there too.

## Import for one site

Use when a login wall blocks the task and the user's normal Chrome is already signed in. Ask first, naming the domain: "Import your Chrome cookies for github.com into Surf?" Proceed only on a yes. If the user is not signed in there, ask them to log in inside the Surf window instead ([human unblock](../SKILL.md#login-and-human-unblock)); no import is needed.

Chrome writes new cookies to disk about every 30 seconds, and import reads the file. If the user signs in to normal Chrome just now, wait 30 seconds before importing, or the import misses the new session.

If `Browser().cookie_source()` is `None`, ask which Chrome profile to use (default: `~/.config/google-chrome` on Linux, `~/Library/Application Support/Google/Chrome` on macOS; profile `Default`) and configure it with `set_cookie_source(..., domains=[domain])`.

Close the task's thread, then import:

```python
from surf_agent import Browser, Thread

Thread("research-42").close()
print(Browser().import_cookies_for("github.com"))
```

`import_cookies_for` adds the domain to the allowlist (an all-domain scope stays as is), stops the Surf browser, and imports. Stopping the browser would close every page in it, so it refuses, naming what is open and changing nothing, while a thread, a tab in Surf's window (a person's or a popup's), or another call is open. Do not close other tasks' threads or the user's tabs to get past it: report it to the user. Afterwards reopen the page with the same thread name.

## Force refresh

Close Surf pages first. Global cleanup below is appropriate only when the user owns all remembered threads; otherwise coordinate with their owners:

```python
from surf_agent import Browser

browser = Browser()
browser.close_matching("*")
browser.stop_bridge()
print(browser.import_cookies())
```

An explicit import bypasses source-fingerprint suppression. It still refuses an active or unproven destination. Close any manual Chrome process using that profile before retrying. Stopping the bridge can affect other tasks; do not interrupt their work silently.

## Compatibility failures

Source and destination must use the same Chrome family, belong to the same OS user, and have matching `Local State.os_crypt` metadata (macOS Chrome writes none, which matches none). Source Chrome can stay open: Surf reads its cookie database with SQLite online backup. Imported cookies stay encrypted, so Surf's Chrome must read the same key as the source: the OS password store on Linux, the `Chrome Safe Storage` Keychain item on macOS; Patchright disables its incompatible automation defaults.

On macOS, reading another app's data needs a one-time permission for the app running Surf (terminal or agent): accept macOS's prompt to access other apps' data, or grant it under System Settings → Privacy & Security → Full Disk Access. Without it the import fails with `Operation not permitted`.

Validation and identity failures stop startup instead of silently accepting stale cookies. Correct the reported mismatch and retry explicit import with the destination inactive.

## Disable future imports

Only with user intent:

```python
from surf_agent import Browser

Browser().reset_cookie_source()
```

Resetting configuration does not remove cookies already present in Surf.
