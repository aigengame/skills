---
name: colab-gpu
description: Acquire the first available Google Colab G4, A100, or L4 session. Use one script to schedule parallel Colab CLI requests, stop new attempts on success and account for duplicate allocations.
---

# Acquire one Colab GPU

Return the first successful allocation. Accept either A100 size. Never discard a
session because of its memory size or missing hardware measurements. Hand off
the verified winner promptly and finish accounting for pending allocations.

Use Python 3.10+ and an authenticated `colab` CLI on a POSIX host. The
adapter targets [google-colab-cli 0.8.1](https://github.com/googlecolab/google-colab-cli/tree/v0.8.1).
Run the commands from this skill directory. Keep a single account for the run.
[Availability varies](https://research.google.com/colaboratory/faq.html) even with
compute units. More than one allocation can briefly incur charges. Start a live
run only when the user has authorized GPU acquisition.

## Choose the requests

Preview the [configuration](config.json) and [scheduling policy](scripts/poll.py)
offline.

```sh
python3 scripts/poll.py
```

The default order has six slots, two each for G4, A100 and L4. The
`a100-hm` route requests extra host RAM. This flag does not guarantee GPU memory.
The [example trace](example.json) uses the default policy and its attempt IDs.
Run `python3 scripts/poll.py --replay example.json` with the default configuration.
The first A100 wins even when a larger one arrives later.

To customize requests, copy the configuration outside the skill.
Preview it with `python3 scripts/poll.py --config PATH`. Pass the same
`--config PATH` to the coordinator.

- Define each request shape once in `routes` with `gpu` and `high_mem`.
  Use GPU options supported by `colab new --help`. The CLI ignores
  `--high-mem` for L4. Define one L4 route with `high_mem` set to `false`.
- List route names in `policy.order`. Each position is a slot for one
  in-flight allocation. The script assigns slot numbers starting at zero.
  Repeat a name for additional slots. Omit it to exclude that route.
  The scheduler cycles through eligible slots in order.
- Set `policy.parallel` to limit concurrent allocations across all slots.
  For example, `"order": ["l4", "a100-std", "l4"]` with `"parallel": 2`
  allows at most two simultaneous requests across three slots.
- The defaults allow up to six concurrent requests. Starts are at least two
  seconds apart and identical requests are at least six seconds apart.
- The defaults allow 24 starts within 600 seconds. Each wait array contains
  the initial lower bound, upper bound and cap in seconds. Repeated failures
  increase the randomized delay. Identical requests share a cooldown.
- A rejected shape disables that route. Reconciled HTTP 502, 503 and 504
  errors delay only that route. Authentication errors or uncertain
  ownership stop new requests.
- Allocation refusals (HTTP 412) and rate limits (HTTP 429) delay all routes.
  The coordinator counts each type separately across all routes for the run.
  Set `policy.refused_limit` (default 6) and `policy.throttle_limit` (default 3)
  to positive integers. Reaching either limit stops new requests. The report's
  `stop` field identifies the limit as `refused_limit` or `throttle_limit`.
  For HTTP 429, the coordinator honors a longer `Retry-After` delay if the CLI
  prints it in whole seconds.

## Start one coordinator

Run the script directly or delegate the entire acquisition to one subagent
while the main agent works on another task. Give the subagent the skill
directory, run path and any custom configuration. Ask it to report the
verified winner immediately and continue monitoring through cleanup.

Choose a fresh, absolute path in a private, persistent location outside the
project. For example, set `RUN="$HOME/.colab-gpu-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"`.
The [coordinator](scripts/acquire.py) creates this directory. Keep it until
the session has been released. Run the following command once per acquisition.

```sh
python3 scripts/acquire.py start --run-dir "$RUN"
```

The coordinator checks the initial session inventory before it starts any
allocation. It launches a separate `colab new` subprocess for each attempt
and manages all retries, cooldowns and duplicate releases.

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
   `done: true`. Late requests can still succeed. Report the final
   `elapsed_s`, attempt count, confirmed releases and attempt IDs that need
   review. Do not terminate the coordinator at handoff.

`pending`, `released` and `review` list attempt IDs starting at 1. Look up
each ID under `jobs` in `state.json`. For example, `review: [1]` refers to
`jobs["1"]`. A slot can serve multiple attempts.

To cancel before success, run `python3 scripts/acquire.py cancel --run-dir "$RUN"`.
Allow time for pending requests and cleanup after cancellation or the deadline.

The caller needs both the path and the name, for example
`colab --config "$CONFIG" status -s "$SESSION"`. Retain that session for the
caller. Do not print the contents of CLI files or authentication output.

Exit 0 means a clean handoff. Exit 1 means no winner. Exit 2 with a final
report means some requests require review, even if a winner exists. If there
is no final report, use `state.json` to identify unfinished jobs. Check their
private configurations with `colab --config "$CONFIG" sessions` before any
further allocation. Keep unresolved sessions intact and report them.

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
Compare `inventory_s`, `first_start_s`, the winner times and `finished_s`.
Each completed attempt shows its outcome, the HTTP status when identifiable,
and the durations of the CLI request and inventory lookup (`request_s` and
`lookup_s`). A null value indicates unavailable data. `backoff_skipped`
gives the reason a failed request did not schedule another wait.
