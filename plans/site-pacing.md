---
status: open
---

## Goal

Surf paces browser actions by default: each thread waits a moment between its own actions, and
page loads of one site are spaced apart across every thread, so agents stop hitting a site in
bursts.

## Intention

Frequent visits to one site made Cloudflare answer 520 (confirmed caused by frequency). Only
Google search was paced, inside the `surf-google-search` CLI. The general opt-in
`do --pace natural` left with the action CLI (6fb553c) and was never brought to the Python API,
so `Thread.open()` loops and parallel threads on one site run unthrottled.

## Behavior

- **Which pages.** Public sites only: http(s) URLs with a registrable domain, the browser's own
  notion of a site (eTLD+1 by the Public Suffix List, private suffixes included, so
  `a.github.io` and `b.github.io` are two sites). `file:`, `about:`, `data:`, IP addresses,
  `localhost` and names under no public suffix (`.test`, `.local`) run unpaced, so testing local
  UI stays fast.
- **Which commands.** Paced: `new`, `open`, `back`, `click`, `click-at`, `fill`, `upload`,
  `type`, `press`, `scroll`. Unpaced: observations, `eval`, `wait-for`, `sleep`,
  `answer-dialog`, `focus`, `close`, browser lifecycle.
- **Thread gap.** A paced action on a public site starts at least 0.4–1.0 s (sampled per
  action) after its thread's previous paced action on a public site finished. Each thread
  (popup threads included) has its own.
- **Site slot.** Each site has a next-load time shared by every thread of the bridge.
  - `open`, `new` and `back` take the slot of the site they load (`back`: the current page's
    site) right before the load starts, after launch and window creation, and push it 2–4 s
    (sampled) later.
  - Other paced actions on an open page of the site wait for the slot without taking it: a
    click may load a page, but most clicks don't. After waking they look again, since a load
    may have taken the slot meanwhile.
  - Every navigation request the browser sends (click, form submit, redirect hop, popup,
    iframe) pushes the slot of its site to at least 2 s after it.
- **Wait.** Pacing starts only after the call's own checks (a question blocking the thread, a
  closed popup thread, bad arguments) and Chrome's launch, so a refused call waits for nothing
  and takes no slot. All of a call's waits end within 20 s of its pacing start; a turn past that
  fails with `site_busy` before the call acts on the page, taking no slot (at once when the
  queue already shows it). An `open` that created the thread's window leaves it blank. The
  client allows 20 s extra transport time on paced calls, so a queued call never ends in
  `outcome_unknown`. Waiting for a turn does not spend the page-load timeout.
- **State.** Pacing entries expire once they can no longer delay anything, so renaming or
  closing a thread needs no pacing bookkeeping.
- `surf-google-search` drops its own pacer: the bridge spaces google.com loads. Its
  cross-process search lock and challenge marker stay.

## Decisions

- **Key by registrable domain, not host.** Cloudflare protects a zone (`example.com` and its
  subdomains) and counts a client's requests across it; a crawl moving between `www.` and
  `docs.` hits one budget. Private suffixes count, matching the browser's site.
  `tldextract` with its bundled list is already a dependency (`config.py`).
- **Minimum interval with jitter, not a sliding window or token bucket.** Weighted: stops the
  trigger, bursts included (40), simplicity (25), keeps interactive use fast (20), easy to
  explain (15).
  - Minimum interval 2–4 s: 5, 5, 3, 5 = **4.60**.
  - Token bucket: 4, 3, 5, 3 = 3.80. Allows a burst, which is the trigger.
  - Sliding window (N per minute): 3, 3, 4, 4 = 3.35. Allows the whole budget as one burst.
- **In the bridge, not the client.** Each script runs in a fresh interpreter; the bridge outlives
  them and serves every agent and thread of the profile (ADR 0010).
- **Observe navigation requests, not intercept them.** Routing disables Playwright's HTTP cache
  and puts Surf in the request path. Observing cannot delay a click-triggered load, so paced
  actions on the site wait for its slot instead.
- **Fail with `site_busy` instead of queueing without bound.** The client's transport timeout
  must cover the wait, or a queued call reads as `outcome_unknown` while it may still run.
- **No opt-out.** Not requested; the old CLI's `--pace none` is not carried over.

## Work plan

1. Replace `surf_agent/pacing.py` with `site_of()` and `Pacing` (injectable clock, sampler,
   sleep).
2. Bridge: `PatchrightRuntime(pacing=...)`, pace paced commands in the action path, record
   navigation requests from a context `request` listener.
3. `ErrorCode.SITE_BUSY`; `PACED_COMMANDS` and `MAX_PACING_WAIT_S` in `constants.py`, shared by
   bridge and client; client adds the allowance.
4. `surf-google-search`: remove its pacer.
5. Docs: `SKILL.md`, `docs/python-api.md` (behavior, `site_busy`), Google `cli.md`,
   `AGENTS.md`, ADR 0010's pacing line, new ADR.
6. Test agent pass, review, commit.

## Validation

- `Pacing` against a fake clock: thread gap, site slot, waiting without taking a slot, observed
  loads, `site_busy`, unpaced pages, expiry.
- Runtime with fake pages: two threads opening one site are spaced; a click right after a load
  waits; a local page does not.
- Client: paced calls get the allowance.
- Google search tests without the pacer.
- Full suite; one live run opening one public site twice, measuring the gap.

## Progress

- [x] Plan written.
- [x] Production code and docs (ADR 0016, glossary **Site**). Existing suite green except the
  old pacer tests (`tests/surf-agent/test_pacing.py`, `pacer=` in
  `tests/surf-google-search/test_search_lifecycle.py`), left for the test agent. Live tests
  (`SURF_TEST_LIVE_PATCHRIGHT=1`) pass: they use local pages, which run unpaced.
- [x] Live check, headless, temp profile: two threads opening example.com at once ended 0.4 s
  and 3.3 s in; a scroll right after waited 2.5 s for the site slot, the next one 0.8 s.
- [x] Test agent pass (717f4e2).
- [x] Review round 1 (Gemini 4 Neon): pacing ran at call entry, so refused calls waited and
  took slots, launch and window creation collapsed queued loads into a burst, a sleeping
  click never looked again, and local actions set the thread gap. Fixed: pacing runs after
  the call's checks and launch, loads take their slot in `_load_page`, waits that take no
  slot loop, one 20 s deadline per call. Live tests pass again (540).
- [ ] Review round 2.
- [ ] Final test pass: `tests/surf-agent/test_pacing.py` targets the old `Pacing.turn`.

## Surprises & Discoveries

- A loop that sleeps and looks again spins forever under a fake sleep that does not move the
  fake clock; the old pacing tests have one (`sleep_advances=False`), and a full run grew to
  47 GB before another session killed it. Run tests under `systemd-run --user --scope -p
  MemoryMax=4G -p MemorySwapMax=0` while they change.

## Outcomes & Retrospective
