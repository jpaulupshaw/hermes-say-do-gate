# Hold-stream decision: `annotate` vs `observe`

Decision memo for P5.3 (`IMPROVEMENT-PLAN.md` Phase 5.3). Docs only — no code
change. Measured on branch `wt/sdg-p5-3-hold-stream-memo`, base `c9f6f60`,
dev venv Python 3.14.7, this machine.

## Recommendation

**Keep per-profile choice. Do not change the code default (already `observe`
in `config.py:7` and `plugin.yaml:12`).**

Specifically:

- **Interactive default profile (`~/.hermes/config.yaml`, currently
  `mode: annotate`) → switch to `observe`.** This is a live-config change for
  Paul to make, not part of this card. The code default already is `observe`;
  only the explicit profile setting overrides it.
- **`saydodemo` stays `annotate`.** Short demo replies, and pre-read flagging
  is the point of the demo.
- **No global `annotate` default.** The hold buys flag timing, not flag
  accuracy (see below). Making every profile pay for it with lost streaming
  on every turn is the wrong trade.

## What the hold actually is

`annotate` registers `transform_llm_output` with `hold_stream=True`
(`__init__.py:31-34`). Upstream then:

- sets `agent._hold_stream` at turn start (`agent/conversation_loop.py:1688-1689`);
- suppresses every stream delta while generating
  (`agent/stream_delivery.py:62-68` `_deliver_to_stream_callbacks` returns
  early; same guard in `chat_completion_helpers.py:2846`);
- delivers the reply only after generation completes, via
  `apply_llm_output_transform` (`agent/turn_finalizer.py:509-547`).

There is **no sleep or extra delay in the finalizer**. The finalizer runs the
gate once, on the complete reply. So the user-visible hold is:

> **hold = whole generation time + finalizer transform time**

`observe` streams as the model generates; its finalizer call runs after the
text is already on screen and only stores a next-turn nudge (`gate.py:134-139`).
Its finalizer time therefore does not delay the user at all.

The hold is unconditional on the verdict. `hold_stream` is decided at turn
start, before any claim is seen. Clean replies are held exactly like flagged
ones — verified below.

## Measured numbers

### Method

Three probes, all driven by synthetic replies (filler sentences, no tools
recorded, empty ledger; flagged variant ends with one unbacked claim,
"All tests pass.", clean variant has none; claim counts verified: flagged = 1,
clean = 0):

1. **Gate only** — `Gate.on_transform` in-process, fresh `Gate` per rep,
   warmup discarded. Isolates `extract_claims` + `match` + render.
2. **Real finalizer** — `tests/test_upstream_e2e.py` pattern: fresh
   `HERMES_HOME`, real `discover_plugins`, real `invoke_hook`, real
   `agent.turn_finalizer.apply_llm_output_transform`. Only the finalizer
   call was timed. 5 subprocesses per mode.
3. **Stream gating** — real `agent.stream_delivery.StreamDeliveryMixin._deliver_to_stream_callbacks`
   with `_hold_stream` toggled: 20 deltas offered, counting pre-finalizer
   deliveries.

### Gate only (median, ms)

| Reply | Chars | annotate, flagged | observe, flagged | annotate, clean | observe, clean |
|---|---:|---:|---:|---:|---:|
| 20 sentences | 1,625 | 1.32 | 1.34 | 1.31 | 1.31 |
| 100 sentences | 8,105 | 6.69 | 6.58 | 6.59 | 5.61 |
| 400 sentences | 32,705 | 22.54 | 25.21 | 21.49 | 21.51 |
| 1,600 sentences | 131,705 | 97.35 | 89.18 | 99.71 | 97.99 |

Gate time is mode-independent and verdict-independent. The plan's "~20 ms"
is a long-reply figure: ~23 ms at 32.7k chars, ~6.7 ms at 8.1k.

### Real finalizer, post-warmup (median, ms)

| Reply | Chars | annotate | observe | held (annotate / observe) | footer |
|---|---:|---:|---:|---|---|
| 20 sentences | 1,625 | 1.72 | 1.65 | True / False | annotate only |
| 100 sentences | 8,105 | 6.14 | 6.14 | True / False | annotate only |
| 400 sentences | 32,705 | 23.04 | 22.94 | True / False | annotate only |
| 400 sentences, clean | 32,689 | 23.85 | 23.58 | True / False | none |
| 1,600 sentences | 131,705 | 94.19 | 95.36 | True / False | annotate only |

Finalizer − gate-only medians range −3.2 to +2.4 ms: **upstream dispatch
overhead is indistinguishable from noise (~0 ms)**. The finalizer adds
nothing beyond the gate itself.

One exception: the **first** transform call in a fresh process costs
41.4–51.9 ms in both modes (10/10 subprocesses). It is a one-time dispatch
warmup, not per-turn and not hold-related — a second, identical 100-sentence
reply immediately after it cost 6.1 ms.

No reply was ever withheld (`withheld=False` in 100/100 finalizer rows);
`held` matched the configured mode in every row.

### Stream gating

- `_hold_stream=True` (annotate): **0 / 20 deltas delivered** before the finalizer.
- `_hold_stream=False` (observe): **20 / 20 deltas delivered**.

### The generation side (estimate, not measured)

No model was run for this memo, so generation time is modelled, not measured:
tokens ≈ chars/4. The conclusion does not depend on the rate.

| Reply | ~tokens | First display, annotate @ 40 tok/s | @ 200 tok/s | Finalizer added |
|---|---:|---:|---:|---:|
| 100 sentences | 2,026 | 50.7 s | 10.1 s | 6.1 ms |
| 400 sentences | 8,176 | 204.4 s | 40.9 s | 23.0 ms |
| 1,600 sentences | 32,926 | 823.2 s | 164.6 s | 94.2 ms |

Even at 200 tok/s, a 400-sentence reply is withheld ~1,800× longer than the
finalizer takes. **Perceived slowness in annotate is generation time, not the
gate, not the finalizer.** Anyone debugging "annotate feels slow" should look
at the model, not this plugin.

## Trade-off

| | `annotate` | `observe` |
|---|---|---|
| Streaming | Lost on **every** turn, flagged or not — blank screen for the whole generation | Kept; first tokens arrive as generated |
| Flag visibility | User sees the `[say-do]` footer with the reply, before acting on it | User never sees it; the agent gets a one-line nudge next turn only |
| Correction | Footer sits in the reply's own history | Only fires if the user prompts again; a session that ends leaves the claim uncorrected |
| Post-generation cost | 1.3–95 ms depending on reply length | Same ms, but off the critical path |

`annotate`'s only advantage is *when* the flag appears. Its only cost is
*how long* the user waits to see anything at all. For short, claim-heavy
replies that trade is fine. For long interactive replies it is not: the user
pays minutes of blank screen on turns that may contain no claim at all.

## Caveats

- Synthetic filler replies, single trailing claim, empty ledger. Replies
  dense with claims will cost more in `match`; this branch predates the
  Phase 5.1 window index, so do not extrapolate these ms to a many-claim
  pathological turn. The hold conclusion (generation ≫ finalizer) survives
  any plausible matcher cost.
- Generation rates above are illustrative arithmetic, not measurements.
- Probes were scratch scripts, not committed (docs-only card); the numbers
  above are reproducible from the `tests/test_upstream_e2e.py` driver by
  timing `apply_llm_output_transform` and, for gate-only, by calling
  `Gate.on_transform` directly.

## Follow-up (not done here)

Paul: flip the default profile's `say-do-gate` mode from `annotate` to
`observe` in `~/.hermes/config.yaml`; leave `saydodemo` on `annotate`.
No code, `plugin.yaml`, or `config.py` change is needed — the default
already is `observe`.
