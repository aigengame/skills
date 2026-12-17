---
name: colab-gpu
description: Acquire one Google Colab GPU runtime with bounded parallel requests through the Colab CLI. Use when a user wants the first available G4, A100, or L4 session. Stop the other workers and account for duplicate allocations.
---

# Acquire one Colab GPU

Return the first successful allocation. Accept either A100 size. Never discard a
session because of its memory size or missing hardware measurements. Finish at
session handoff.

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

## Run the coordinator and workers

Choose a fresh, absolute path in a private, persistent location outside the
project. For example, set `RUN="$HOME/.colab-gpu-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"`.
Pass the expanded path to each agent. The [coordinator](scripts/acquire.py)
creates this directory. Keep it until the session has been released.

1. Start the coordinator in a process that can continue while the agents run.
   Wait for `state.json`. If the process exits, inspect the result first.

   ```sh
   python3 scripts/acquire.py start --run-dir "$RUN"
   ```

2. Launch one subagent per configured ID in parallel, six by default. Give
   each the skill path, run path and its own ID. Each subagent runs only
   the following command with its assigned number and waits for exit.

   ```sh
   python3 scripts/acquire.py worker --run-dir "$RUN" --id 0
   ```

   The worker submits requests to the coordinator. Only the coordinator
   starts CLI processes, tracks results and releases duplicates. If delegation
   is unavailable, use `start --local` in step 1 instead and skip step 2.
   Never start both modes for the same acquisition.

3. The first successful reply stops polling. Workers exit on the stop signal.
   Leave the coordinator running until its final JSON report has `done: true`.
   In-flight requests can still succeed. To cancel before success, run
   `python3 scripts/acquire.py cancel --run-dir "$RUN"`. Allow time for pending
   requests and cleanup after cancellation or the deadline.

## Hand off the result

Report the winner's `session`, private CLI `config` path, requested route,
elapsed time, attempt count, confirmed releases and outstanding review IDs.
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
