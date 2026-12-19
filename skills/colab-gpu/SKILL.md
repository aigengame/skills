---
name: colab-gpu
description: Acquire the first available Google Colab GPU session using bounded parallel CLI requests, stopping new attempts on success and accounting for duplicate allocations. Use when a task accepts any of several Colab GPU types (defaulting to L4, A100, or G4) and needs one verified session quickly without leaving extra paid runtimes running.
---

# Acquire one Colab GPU

Return the first successful allocation. Accept either A100 size. Never discard a
session because of its memory size or missing hardware measurements. Hand off
the verified winner promptly and finish accounting for pending allocations.

Use Python 3.10+ and an authenticated `colab` CLI on a POSIX host. The
adapter targets [google-colab-cli 0.8.1](https://github.com/googlecolab/google-colab-cli/tree/v0.8.1).
The scripts resolve the bundled `config.json` relative to their own path, so you
can run them by path from any working directory (examples below assume the skill
directory). Keep a single account for the run.
[Availability varies](https://research.google.com/colaboratory/faq.html) even with
compute units. More than one allocation can briefly incur charges. Start a live
run only when the user has authorized GPU acquisition.

## Choose the requests

Preview the [configuration](config.json) and [scheduling policy](scripts/poll.py)
offline.

```sh
python3 scripts/poll.py
```

The default configuration defines five named routes (`l4`, `a100-std`, `g4`,
`a100-hm`, and `t4`) and defaults `policy.order` to three slots: `l4`,
`a100-std`, and `g4`. The `a100-hm` route requests extra host RAM and does not
guarantee GPU memory; include it explicitly when the task needs high host RAM.
The [example trace](example.json) uses the default policy and its attempt IDs.
Run `python3 scripts/poll.py --replay example.json` with the default configuration.
The first verified allocation wins even when a larger GPU arrives later.

To match a task's GPU requirements without copying the full file, override
`policy.order` with `--order`:

```sh
python3 scripts/poll.py --order l4,t4
```

Pass the same `--order` value to `scripts/acquire.py start`. To customize routes
or policy limits, copy `config.json` outside the skill, preview it with
`python3 scripts/poll.py --config PATH`, and pass the same `--config PATH` to
the coordinator.

- Define each request shape once in `routes` with `gpu` and `high_mem`.
  Use GPU options supported by `colab new --help`. The CLI ignores
  `--high-mem` for L4. Define one L4 route with `high_mem` set to `false`.
- List route names in `policy.order` (or pass `--order`). Each position is a
  slot for one in-flight allocation. The script assigns slot numbers starting
  at zero. Repeat a name for additional slots. Omit it to exclude that route.
  The scheduler cycles through eligible slots in order.
- Set `policy.parallel` to limit concurrent allocations across all slots.
  For example, `"order": ["l4", "a100-std", "g4", "t4"]` with `"parallel": 3`
  allows at most three simultaneous requests across four slots.
- The defaults allow up to three concurrent requests. Starts are at least three
  seconds apart and identical requests are at least six seconds apart.
- The defaults allow 24 starts within 600 seconds. Each wait array contains
  the initial lower bound, upper bound and cap in seconds. Repeated failure
  waves increase the randomized delay. Identical requests share a cooldown, and
  concurrent failures from attempts already in flight in the same wave do not
  double-increment the backoff delay.
- A rejected shape disables that route. HTTP 502, 503 and 504 errors delay only
  that route. Authentication errors (including missing or unrefreshable OAuth
  tokens) or uncertain ownership stop new requests.
- Allocation refusals (HTTP 412) and rate limits (HTTP 429) delay all routes.
  The coordinator counts each qualifying response separately across all routes
  for the run, while coalescing same-wave backoff delay increases. Set
  `policy.refused_limit` (default 6) and `policy.throttle_limit` (default 3) to
  positive integers. Reaching either limit stops new requests. The report's
  `stop` field identifies the limit as `refused_limit` or `throttle_limit`.

## Start one coordinator

Run the script directly or delegate the entire acquisition to one subagent
while the main agent works on another task. Give the subagent the skill
directory, run path and any custom `--order` or `--config`. Ask it to report the
verified winner immediately and continue monitoring through cleanup.

Choose a fresh, absolute path in a private, persistent location outside the
project. For example, set `RUN="$HOME/.colab-gpu-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"`.
The [coordinator](scripts/acquire.py) creates this directory. Keep it until
the caller releases the session. Run the following command once per acquisition.

```sh
python3 scripts/acquire.py start --run-dir "$RUN"
```

The coordinator checks the initial session inventory before it starts any
allocation. It launches a separate `colab new` subprocess for each attempt
and manages all retries, cooldowns, duplicate releases, and final inventory
reconciliation.

## Hand off the winner and finish cleanup

Read the coordinator's JSON lines or the private `state.json`. All times
are seconds from coordinator startup unless marked as durations.

1. **Receipt.** The first successful reply stops new starts.
   `winner.received_s` records when the CLI reported success. If the reply
   was lost, it records when the inventory lookup recovered the assignment.
   The earliest receipt before the deadline takes priority. Verification
   can finish after the deadline. If ownership of the first success is
   unclear, the coordinator reports it for review.
2. **Handoff.** As soon as a report contains a winner with `verified_s`,
   give the caller its `session`, private `config` path and requested route. The
   coordinator has verified the unique assignment outside the initial
   inventory. The caller can use it while `done` is still false.
3. **Completion.** Keep the coordinator running and monitor it until
   `done: true`. Late requests can still succeed. When any attempt may have
   allocated a session, the coordinator runs one final inventory snapshot after
   pending requests finish to check whether any unowned session or reappearing
   released session remains visible (runs with only `fatal` or `rejected`
   results skip that lookup). Report the final `elapsed_s`, attempt count,
   confirmed releases, `final_inventory` status (`ok`, `skipped`,
   `query_failed`, or `unexpected_sessions`), and attempt IDs that need review.
   Do not terminate the coordinator at handoff.

`pending`, `released` and `review` list attempt IDs starting at 1. Look up
each ID under `jobs` in `state.json`. For example, `review: [1]` refers to
`jobs["1"]`. A slot can serve multiple attempts.

To cancel before success, run `python3 scripts/acquire.py cancel --run-dir "$RUN"`.
Allow time for pending requests and cleanup after cancellation or the deadline.

The caller needs both the path and the name, for example
`colab --config "$CONFIG" status -s "$SESSION"`. Retain that session for the
caller. Do not print the contents of CLI files or authentication output.

Exit 0 means a clean handoff. Exit 1 means no winner. Exit 2 with a final
report means some requests or the final inventory check require review, even if
a winner exists. If there is no final report, use `state.json` to identify
unfinished jobs. Check their private configurations with
`colab --config "$CONFIG" sessions` before any further allocation. Keep
unresolved sessions intact and report them.

Only release an extra allocation whose unique job name still maps to its
recorded endpoint, outside the initial inventory and distinct from the winner.
Verify its removal. Never use a name prefix, an unknown `[?]` entry or the
inventory difference alone to infer ownership. Never stop all sessions.

## Inspect a recorded run offline

```sh
python3 scripts/poll.py --summary "$RUN/state.json"
```

The summary reads a live or completed snapshot. It omits aliases, endpoints,
private paths and raw CLI output. Use `--replay` only for synthetic traces.
Compare `inventory_s`, `first_start_s`, the winner times, `final_inventory`,
and `finished_s`. Each completed attempt shows its outcome, the HTTP status when
identifiable, and the durations of the CLI request and any per-attempt inventory
lookup (`request_s` and `lookup_s`). A null value indicates unavailable data.
`backoff_skipped` gives the reason a failed request did not schedule another
wait.
