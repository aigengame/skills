---
name: colab-gpu
description: Acquire one Google Colab GPU runtime with bounded parallel requests through the Colab CLI. Use when a user wants the first available G4, A100, or L4 session. Stop the other workers and account for duplicate allocations.
---

# Acquire one Colab GPU

Return the first successful allocation. Accept either A100 size. Never discard a
session because of its memory size or missing hardware measurements. Hand off
the verified winner promptly and finish accounting for pending allocations.

Use Python 3.10+ and an authenticated `colab` CLI on a shared POSIX host. The
adapter targets [google-colab-cli 0.8.1](https://github.com/googlecolab/google-colab-cli/tree/v0.8.1).
Run the commands from this skill directory. Keep a single account for the run.
[Availability varies](https://research.google.com/colaboratory/faq.html) even with
compute units. More than one allocation can briefly incur charges. Start a live
run only when the user has authorized GPU acquisition.

## Choose the requests

Preview the [configuration](config.json) and [scheduling policy](scripts/poll.py)
without making any requests.

```sh
python3 scripts/poll.py
python3 scripts/poll.py --replay example.json
```

Workers 0 and 1 request G4, 2 and 3 request A100, and 4 and 5 request L4.
Worker 2 requests extra host RAM. This flag does not guarantee GPU memory.
[The example](example.json) keeps the first A100 even when a larger one arrives later.

For a restricted selection, copy the configuration outside the skill. Remove
unwanted routes and their worker IDs from `policy.order`. Pass the same
`--config PATH` to the preview and the coordinator. Each worker ID must occur
once in the routes and once in the order. Use only GPU options supported by
`colab new --help`.

- The order sets priority among available workers. At most six requests can be in
  flight. Space starts by two seconds and identical requests by at least six.
- The defaults allow 24 starts within 600 seconds. Each wait array contains
  the initial lower bound, upper bound and cap in seconds. Repeated failures
  increase the randomized delay. Identical requests share a cooldown.
- A rejected shape disables that route. Reconciled 502, 503 and 504 errors
  delay one route. Allocation refusals and rate limits delay all routes.
  Three such responses stop new requests. Respect any longer server delay.
  Authentication errors or uncertain ownership stop new requests.

## Choose one launch mode

Choose a fresh, absolute path in a private, persistent location outside the
project. For example, set `RUN="$HOME/.colab-gpu-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"`.
The [coordinator](scripts/acquire.py) creates this directory. Keep it until
the session has been released. Start only one coordinator per acquisition.
Both modes use the same requests, spacing, limits and ownership checks.

**Default with subagents.** Start the coordinator in a persistent process and
launch one subagent per configured ID in parallel, six by default. Launch them
in `policy.order` without waiting for the initial session inventory.

```sh
python3 scripts/acquire.py start --run-dir "$RUN"
```

Give each subagent the skill path, the expanded run path and its ID. Each runs
only the worker command with its assigned number and waits for exit.

```sh
python3 scripts/acquire.py worker --run-dir "$RUN" --id 0
```

Workers wait up to 30 seconds for the initial `state.json`. They can queue
while the coordinator reads the inventory. Only the coordinator can start CLI
requests. It must confirm the initial inventory before the first allocation.

**Low latency with `--local`.** Use this mode when the user prioritizes
startup speed or delegation is unavailable. The coordinator schedules all
configured IDs itself as soon as the inventory is ready. Skip the subagents.

```sh
python3 scripts/acquire.py start --local --run-dir "$RUN"
```

## Hand off the winner and finish cleanup

Read the coordinator's JSON lines or the private `state.json`. All times
are seconds from coordinator startup unless marked as durations.

1. **Receipt.** The first successful reply stops new starts. Workers exit.
   `winner.received_s` records when the CLI reported success. If the reply
   was lost, it records when the inventory lookup recovered the assignment.
   A worker exit or a stop file alone does not establish ownership.
2. **Handoff.** As soon as a report contains a winner with `verified_s`,
   give the caller its `session`, private `config` path and requested route. The
   coordinator has verified the unique assignment outside the initial
   inventory. The caller can use it while `done` is still false.
3. **Completion.** Keep the coordinator running and monitor it until
   `done: true`. Late requests can still succeed. Report the final
   `elapsed_s`, attempt count, confirmed releases and IDs that need review. Do not
   terminate the coordinator at handoff.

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
