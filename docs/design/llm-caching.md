# Design: prompt caching — where the classifier bill actually goes, and how to cut it

Status: **option 1 built and on by default on Vertex** (`TMUXRC_PROMPT_CACHE=0` turns it
off). Companion to
[parse-cadence.md](parse-cadence.md), which decides *when* we call the LLM; this doc
decides *what each call should cost*. Everything here is grounded in live probes run
against the production model (Vertex `gemini-3.1-flash-lite`, 2026-08-15) and the fleet
OTel dataset — not provider marketing.

## The finding that motivates everything else

Measured before the cache existed (the uncached baseline): every classify call re-sends the same ~6k-token parser prompt, and we earn **zero
cache discount for it**. Probes replaying the byte-exact production system prompt with
fresh pane content — the daemon's exact shape — hit Vertex's implicit cache **0 times
in 14 attempts**, even while the live fleet was hammering that prefix. The sister
project's caching experiments (the main app repo's `docs/design/docs/architecture/llm-integration/gemini-caching.md`) found the same thing:
Gemini's "prefix caching" does not, in practice, match a shared prefix followed by
divergent content. It matches *request extension* — the new request must begin with the
previous request, byte for byte.

The call layout itself is not the problem. The stable prefix (system prompt + a
one-line pane header) is ~6,070 tokens before the first churning byte, fleet-global,
and clears every provider's cache minimum. On Claude (one `cache_control` breakpoint)
or OpenAI (automatic prefix matching) this exact shape would cache today. Vertex is the
odd one out, and we happen to be on Vertex.

Scale of the miss: the system prompt is ~53% of the median call (10.5k tokens in), and
the classifier runs ~$5/day fleet-wide at real prices. A cached prefix bills at 10% of
list, so the theoretical recovery is **40–45% of the classify bill** — real money at
fleet scale, and the fraction grows if the fleet does.

(A second, embarrassing finding, fixed separately: the daemon's cost constants were
still 2.5-flash-lite's prices after the move to 3.1 — all reported costs were ~2.5×
under reality, and `cached_content_token_count` was discarded, so hit rate wasn't even
observable. The instrumentation fix is its own PR; this doc assumes it.)

## Options considered

### 1. Explicit CachedContent holding the parser prompt — **chosen**

Vertex's explicit cache API is the one mode whose cache hit is certain rather than
stochastic, and probes confirmed it: create a `CachedContent` holding the system prompt, pass `cached_content`
instead of `system_instruction`, and every call reports exactly the prompt's 6,055
tokens cached — 3/3 hits, deterministic, latency unchanged. Storage is ~$0.15/day per
continuously renewed cache (one per distinct prompt in use) at a 1h TTL; the read discount is 90%. Expected net: **−40–45% of the classify
bill**, with the model seeing byte-identical tokens — no prompt change, no behavior
change, no eval-harness burden. As built, each daemon makes and renews its own caches,
keyed on the prompt's hash, and drops one Vertex refuses (below).

One trust caveat, hence the flag and the A/B: there is an unresolved mid-2026 report of
this exact model reporting cached tokens in usage metadata while billing full price.
The scoreboard for the A/B is the **GCP billing export**, not usage metadata.

How it behaves, and why:

- **Every parser prompt gets its own cache, hint and all.** A request that names a cache
  cannot carry its own system instruction, and `classify()` appends a hint to the prompt for
  some panes (every Codex pane, Antigravity, Freehand, background terminals, the review tab).
  Moving those hints into the user turn changed what the model answered, so the hinted prompt
  is cached whole instead, under its own hash. There are a handful of such prompts, and each
  lives only while panes that need it are being read. Other calls (summaries, the judge) are
  not cached.
- **A read never waits for the cache.** It is made and renewed on a background thread, one
  request in flight per prompt; a failed renewal keeps the cache in use to the end it had; until it is ready, reads are uncached. If Vertex refuses a
  cached read (400, 403, 404), the same read is sent again uncached, the cache is dropped,
  and the next attempt is minutes away. A 429 or a timeout is the service, not the cache,
  so it is not retried and takes the shared backoff.
  A refusal of the request itself (a passing 403 on model access, say) drops a healthy cache
  too. That costs one more write and at most an hour of overlapping storage, and telling the
  two apart across concurrent reads and renewals would cost far more code than it saves.
- **A daemon uses only caches it made.** A cache is found by the hash of its prompt, so a
  prompt edit gets a new one, but never adopted from the project by name after a restart:
  Vertex cannot show what a listed cache holds, and anyone who can make caches in the
  project could make one under that name. A restart pays one more write and leaves the old
  cache to expire within the hour. One owner per cache also keeps its storage counted once.
  Use renews the one-hour TTL at its half; nothing deletes a cache, an unused one expires.
  Only pane reads of the classifier model are cached, and only when its storage price is
  known: Flash-Lite's list price is built in, any other model needs `TMUXRC_CACHE_PER_M_H`,
  as its token prices need `TMUXRC_IN_PER_M`. A guessed price would make the ledger lie.
- **What the cache bills is on the ledger**, as kind `prompt-cache`: the tokens written at
  the input rate when it is made, and storage for every stretch its expiry is pushed out,
  at that storage price. Storage at Flash-Lite's list price costs what about four and a
  half reads save, so a cache pays for itself at a few reads an hour and an idle host pays
  for at most the hour after its last read. The reads' own lines price their cached tokens
  at 10%.
- **Why on by default.** On the same eval inputs, made unique per read as pane text is,
  usage metadata reported the whole prompt cached on every read. Priced at the 10% rate,
  that is an estimated cut of about four fifths in cost per read on eval-sized inputs, which
  are mostly prompt; pane reads in use carry more screen text, so they save a smaller share.
  The full eval scored the same with the cache on and off within its noise (the samples that
  differed flip both ways when rerun either way), and the reads the A/B compared answered
  the same. A setting nobody turns on saves nothing, so it is on wherever the provider is
  Vertex, with one setting to turn it off. These savings are estimates from usage metadata;
  that cached tokens bill at the discount is not yet confirmed on the billing export, which
  remains the final check.

### 2. Conversation-shaped calls (append-only transcript per pane) — deferred

The intuition: keep every prior turn identical and append only what's new, so each
request extends the last and implicit caching finally matches. Probes confirm the
mechanism works (extension requests hit 4/5 times, caching ~90% of the prior request),
and the "must call often enough to stay warm" worry dissolves on the data: 96% of a
pane's parses come within 60 seconds of its previous one — busy panes keep themselves
warm, and the 4% that go cold are idle panes whose parses are rare and cheap anyway.

Deferred because the economics only *tie* option 1 while carrying real risk. Cached
tokens cost 10% — a transcript that grows ~2k tokens per call re-buys its own history
at a discount until a periodic compaction (itself a full-price, cache-busting write)
resets it; net saving models out to ~−47% at a 20k-token cap, indistinguishable from
option 1's guaranteed −40–45%. Hit rates are stochastic where option 1's are certain —
including a reproducible implicit-cache dead zone right in our 9–17k operating range.
And it's the largest change on the table: a per-pane transcript state machine,
compaction policy, re-validated prompts (the transcript subsumes today's prior-frames
and recent-events feedback — a genuine continuity upside, but also adjacent to a known
repetition-degeneration failure mode the watcher already defends against). The hybrid —
explicit-cached system prompt *under* an implicit-cached transcript, ~−60% — is the
natural second step if the bill ever justifies it. Bank the guaranteed cut first.

### 3. Provider swap (the seam already exists) — measure, don't assume

The env-swappable model and the per-call telemetry were built for exactly this
comparison. Current-generation small OpenAI models list ~5× cheaper than flash-lite
*before* caching, with automatic prefix caching that our existing call shape would hit
without modification. Whether classification quality holds is unknown and is the whole
question — the eval harness gates it. This is a measurement to run, not a plan to
commit to.

### 4. Incremental summary maintained on the classify hot path — **rejected**

Proposed as: feed the current session summary into each tick and let the model emit a
delta when something major changes, replacing the periodic deep-read refresh. Rejected
on arithmetic and on correctness. The call it would replace costs ~$0.17/day
fleet-wide; the hot path it would fatten costs ~$5/day and is TTFT-bound — the phone's
perceived responsiveness. A summary field adds output tokens (and hundreds of ms)
precisely on busy ticks, on a model class that already needs trailing-garbage salvage
for its JSON. And a summary maintained only by deltas over 200-line windows drifts — a
game of telephone with no re-baseline — so the scrollback deep read can't be deleted
anyway; the proposal adds a second writer of the same field rather than removing a
call. The staleness it targets has a cheaper fix already sketched in parse-cadence.md:
trigger the deep-read refresh on the work→idle *transition* (where the idle-burst
summary already fires), keeping the cadence as a floor.

## Direction

1. Land the instrumentation truth fix (real prices + cached-token column) and let a day
   of fleet data confirm the ~0% baseline.
2. Explicit CachedContent, on by default on Vertex (done); confirm the discount on the
   billing export.
3. Transition-triggered summary refresh (parse-cadence.md follow-up, ~10 lines).
4. Revisit the transcript hybrid and/or a provider A/B only with cached-token telemetry
   in hand and a bill that justifies the complexity.
