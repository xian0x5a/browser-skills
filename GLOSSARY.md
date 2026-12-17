# Surf

Surf lets AI agents drive a real Chrome on the user's own profile, one named piece of browser work at a time.

## Language

**Thread**:
A named piece of browser work an agent owns, held in a Chrome window of its own.
_Avoid_: tab, window

**Popup**:
A page another page opened, through `window.open` or a link with a target, whether Chrome shows it as a window or a tab.
_Avoid_: new tab, child page

**Popup thread**:
A thread for a popup that a thread's page opened, directly or through its own popups, named after that thread plus a number, such as `app/1`.
_Avoid_: child thread, subthread

**Page event**:
Something a thread's page did that the agent did not see happen: a popup it opened, an alert Surf dismissed, a **Question** answered outside Surf, or a page load that ended on an HTTP error. Reported as a line with the thread's next action.
_Avoid_: effect, notification, change

**Question**:
A `confirm()` or `prompt()` dialog a **Thread**'s page opens, which Surf keeps open for the agent to answer.
_Avoid_: modal, pending dialog

**Site**:
A registrable domain, such as `example.com` with all its subdomains: the unit Surf spaces page loads by, shared by every **Thread**. A private suffix counts as public, so `a.github.io` and `b.github.io` are two sites.
_Avoid_: host, domain, origin
