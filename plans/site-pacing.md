---
status: done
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
  (popup threads included) has its own. Actions wait for nothing else.
- **Site slot.** Each site has a next-load time shared by every thread of the bridge.
  - `open`, `new` and `back` take the next slot of the site they load (`back`: the current
    page's site) right before the load starts, after the call's checks, Chrome's launch and
    window creation, and push it 2–4 s (sampled) later. Slots go in call order.
  - Every navigation request the browser sends (click, form submit, redirect hop, popup,
    iframe) pushes the slot of its site to at least 2 s after it. Those loads are not delayed.
  - A reload of `open` into a new window (its page closed mid-load) continues the same load
    and takes no new slot.
- **Busy.** A load whose slot is more than 20 s away fails with `site_busy`, taking no slot
  and loading nothing (an `open` that created the thread's window may leave it blank;
  `open` checks once before creating it). The client adds 20 s to the transport timeout of
  `open`, `new` and `back` only. Waiting for a slot spends neither the page-load timeout nor
  `open`'s captured responses.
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
- **S1: queue only the loads Surf starts; actions wait only for their thread's gap.** Chosen
  after two review rounds and an advisor round (Gemini 4 Neon agreed). Holding every action
  for the site's slot made the first action after a load wait, let other threads' loads
  postpone an action until `site_busy`, and needed a per-call deadline that raced with
  cancelled calls. Weighted (stops bursts incl. click paging 35, no needless waits 25, no
  starvation 15, simple 25): S1 4.30; hold loads at the network layer 4.25 but infeasible
  (see ADR 0016); S1 plus per-thread click-loop detection 4.15; hold actions without
  re-checking 3.50; round-2 design 2.80. Site-level click-loop spacing (S5) deferred until a
  click loop hits a limit.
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

- `Pacing` against a fake clock: thread gap, site slot, observed loads, `site_busy`, unpaced
  pages.
- Runtime with fake pages: opens of one site are spaced from when each load starts, in call
  order; actions that load nothing wait only for their thread's gap; refused calls take no
  slot; `open`'s reload takes no second slot.
- Client: only `new`, `open` and `back` get the allowance.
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
- [x] Review round 2: the per-call deadline raced with cancelled calls and broke `open`'s
  reload; a woken action could get `site_busy` on a free site; `open` cleared captured
  responses before a possible `site_busy`. The user asked why actions wait at all and
  whether they can starve; they can.
- [x] Advisor round (Gemini 4 Neon) on S1–S4: S1, plus only page-loading calls get the
  client's 20 s allowance; network-layer holding is blocked by `click()` waiting for commit
  and by popup reporting. User chose S1 (G1), interval kept at 2–4 s.
- [x] S1 implemented.
- [x] Final test pass (4f1262a): `test_pacing.py` rewritten for `Pacing.action`/`load`, both
  review rounds' gaps covered, each new test proven red. 556 passed.
- [x] Final review (Gemini 4 Neon): nothing serious. Left as is: no test fires a question
  while a load sleeps for its slot (safe by inspection: the sleep is cancelled before
  `goto`); entry expiry is untested (internal).

## Surprises & Discoveries

- A loop that sleeps and looks again spins forever under a fake sleep that does not move the
  fake clock; the old pacing tests have one (`sleep_advances=False`), and a full run grew to
  47 GB before another session killed it. Run tests under `systemd-run --user --scope -p
  MemoryMax=4G -p MemorySwapMax=0` while they change.

## Outcomes & Retrospective

- Shipped S1: per-thread gap of 0.4–1 s for every paced action on a public site; `open`,
  `new` and `back` take their site's slot, 2–4 s apart in call order, right before the load;
  `site_busy` past 20 s. `surf-google-search` lost its own pacer. Decisions live in ADR 0016.
- Live: two threads opening example.com at once finished 2.6 s apart; a scroll right after
  the load ran at once.
- Retrospective: the first design held every action for the site's slot to cover clicks that
  might navigate. Each fix to it (deadlines, re-check loops) added bugs, and the user's
  question, "an action is not a request", exposed the premise. Pacing what the site sees
  (loads Surf starts) and counting the rest was simpler and closed every finding. Click-driven
  paging stays unspaced until a click loop hits a limit (S5 in ADR 0016).
