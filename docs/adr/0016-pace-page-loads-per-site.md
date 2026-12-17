---
status: accepted
---

# Pace page loads per site in the bridge

Frequent loads of one site made Cloudflare answer 520, and about 60 Google searches within minutes brought a captcha. Only Google search was paced, inside its own CLI; the action CLI's opt-in `do --pace natural` was removed with that CLI, so `Thread.open()` loops and parallel threads hit a site as fast as it answers. The bridge now paces actions on public sites by default. Each thread waits 0.4–1 s between its own actions. Page loads of one site start 2–4 s apart across every thread. An `open` or `back` whose turn is more than 20 s away fails with `site_busy` without loading. Local servers (IP addresses, `localhost`, names under no public suffix) and `file:` pages run unpaced.

## Considered options

Where it lives:

- **In the bridge.** Chosen. Each script runs in a fresh interpreter, while the bridge outlives them and serves every agent and thread of the profile (ADR 0010), so it alone sees all loads of a site.
- **In the client.** Rejected: its state dies with each script, and threads in other processes would not see it.

What it keys on:

- **The registrable domain, private suffixes included.** Chosen. It is the browser's own notion of a site. Cloudflare protects a zone, `example.com` and its subdomains, and counts a client's requests across it.
- **The host.** Rejected: a crawl moving between `www.` and `docs.` would get two budgets against one limit.

How it limits (weighted: stops the trigger, bursts included, 40; simplicity 25; keeps interactive use fast 20; easy to explain 15):

- **Minimum interval with jitter, 2–4 s.** Chosen, 4.60. Never allows a burst, and an agent's turns are seconds apart anyway.
- **Token bucket.** Rejected, 3.80: its burst allowance is the trigger.
- **N loads per minute.** Rejected, 3.35: allows the whole budget as one burst.

How it sees loads:

- **Queue the loads Surf starts; count the rest.** Chosen. `open` and `back` take the site's next slot, in call order, right before the load starts: after the call's own checks, Chrome's launch and the thread's window creation, which would otherwise eat into the interval and let queued loads start together. Every navigation request, a click's, a form's, a redirect hop's or an iframe's, pushes the site's slot. Other actions wait only for their thread's gap.
- **Also hold other actions for the site's slot, since a click may load a page.** Rejected after two review rounds. Most actions load nothing, yet the first one after a load waited 2–4 s. An action holding no slot had to look again after waking, so other threads' loads could postpone it until it failed. A per-call deadline to bound that raced with cancelled calls and broke `open`'s reload.
- **Hold page loads at the network layer (CDP `Fetch` on `Document` requests).** Rejected. Patchright's `click()` waits for the navigation it caused to commit, so a held load fails the click's 5 s action timeout after the click already ran. Patchright reports a popup only once its first navigation commits, so a held popup load loses its announcement. It would not cost the HTTP cache: Patchright disables that only for its own routes.
- **Space click-driven loads once a site shows them** (click and press take slots after two click-driven loads of a site within 10 s). Deferred: it also delays the next click after an ordinary two-step drill-down, and no click loop has hit a limit yet.

## Consequences

- An `open` loop over one site's pages takes about 3 s a page. A click loop through a site's pages is spaced only by the thread's gap and each page's load; several threads doing it at once add up.
- The client adds 20 s to the transport timeout of `open`, `new` and `back`, the longest a load waits for its slot, so a load waiting its turn ends in `site_busy` or its result, never `outcome_unknown`. A wedged load takes that much longer to report. The thread's gap, at most 1 s, fits in the base transport timeout.
- A load Surf did not start itself (a click's, a redirect's, a script's) is counted but not delayed, so it can start right after another load of the site.
- Pacing state lives in the bridge process; a restarted bridge starts with none.
- `surf-google-search` no longer paces itself; its cross-process lock still runs one search at a time.
- No opt-out: none was asked for.
