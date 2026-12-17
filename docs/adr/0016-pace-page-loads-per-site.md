---
status: accepted
---

# Pace page loads per site in the bridge

Frequent loads of one site made Cloudflare answer 520, and about 60 Google searches within minutes brought a captcha. Only Google search was paced, inside its own CLI; the action CLI's opt-in `do --pace natural` was removed with that CLI, so `Thread.open()` loops and parallel threads hit a site as fast as it answers. The bridge now paces actions on public sites by default. Each thread waits 0.4–1 s between its own actions. Page loads of one site start 2–4 s apart across every thread. A call that cannot start within 20 s fails with `site_busy` before it acts. Local servers (IP addresses, `localhost`, names under no public suffix) and `file:` pages run unpaced.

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

- **Observe navigation requests and pace the actions that can cause them.** Chosen. `open` and `back` take the site's next slot right before the load starts, after Chrome's launch and the thread's window creation, which would otherwise eat into the interval and let queued loads start together. Other paced actions wait for the slot without taking it, since most clicks load nothing, and look again after waking, since a load may have taken the slot meanwhile. Every navigation request, a click's, a form's, a redirect hop's or an iframe's, pushes the site's slot. A call is paced only after its own checks pass, so a refused call, such as one blocked by a question, takes no slot.
- **Intercept document requests with routing.** Rejected: routing disables Playwright's HTTP cache and puts Surf in the path of every load.

## Consequences

- A loop over one site's pages takes about 3 s a page. A thread's first action on a site right after another thread loaded it waits for the slot, whatever the action.
- The client adds 20 s to the transport timeout of paced calls, and a call's waits end 20 s after it began, so a call waiting its turn ends in `site_busy` or its result, never `outcome_unknown`. A wedged paced call takes that much longer to report.
- A load Surf did not start itself (a redirect, a script's navigation) is counted but cannot be delayed, so a queued `open` can still start shortly after one.
- Pacing state lives in the bridge process; a restarted bridge starts with none.
- `surf-google-search` no longer paces itself; its cross-process lock still runs one search at a time.
- No opt-out: none was asked for.
