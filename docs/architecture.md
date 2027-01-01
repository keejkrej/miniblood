# Developing Miniblood

[package.blood](../package.blood) selects the native entry point `mcode.main`
and Blood 0.0.22. Follow the [build instructions](../README.md#build-and-try-it-offline)
and run `blood show --callers mcode.runtime.run` from the package root to
find the headless and delegated entry points. The Python fixtures and
upstream SDKs run outside the executable.

The executable starts in [src/main.blood](../src/main.blood). Each
`mcode.<name>` namespace keeps its implementation and tests together in
`src/<name>/`. The shared JSON helpers live in
[src/json.blood](../src/json.blood). Run `blood test src/runtime/` from
the package root to check the agent loop alone.

## Follow a turn

1. `mcode.main` provides the OS and task services.
   `mcode.cli` parses arguments, resolves a workspace and routes the request
   to headless execution, `mcode.ui`, `mcode.acp`, the local
   [Desktop bridges](bridge.md) or a management command.
   The host owns session selection, approval interactions and output framing.
2. `mcode.config` reads the selected profile or explicit configuration.
   `resolve` returns request-private settings, including raw
   credentials. Use the public catalog for display. Keep the resolved object
   out of events, diagnostics and persisted history.
3. `mcode.runtime` assembles system instructions, history, attachments and
   the permitted tool catalog. It runs the model and tool
   loop with a shared deadline and step limit. A tool call and its result
   must stay paired through retries, compaction and resume. Validate structured
   answers and review output before reporting success.
4. The runtime's `Model` service separates the loop from I/O.
   `Model.Live` calls `mcode.providers`, which translates the common chat
   history into the selected API format and reads JSON or server-sent events
   through curl. Tests can supply `Model.Scripted` without a network socket.
5. The runtime checks permissions when advertising and dispatching
   tools. `mcode.tools` validates arguments, workspace paths and file state.
   Keep shell isolation, profile hooks, MCP trust and delegation restrictions
   explicit. A read tool in a restricted mode must never become a write or
   shell call through an alias or nested invocation.
   For [programmatic calls](ptc.md), `mcode.ptc` launches a separate
   [PsychoScript package](../support/psychoscript/package.blood) in Bubblewrap.
   The worker interprets JavaScript and requests child tools over pipes.
   The CLI owns workspace access, validates each request and enforces limits.
6. `mcode.sessions` stores versioned JSON snapshots under the profile,
   keyed by workspace and session ID. Checkpoints lock the revision
   check and atomic replacement. A stale writer must surface a conflict.
   [V2 import](migration.md) validates a completed transcript and creates a
   new snapshot without executing the recorded calls.
   `mcode.bunny` keeps task spaces and working state in a separate SQLite store.
   Headless streaming defers terminal events until after session and requested
   answer-file writes. Keep machine output on stdout and diagnostics on stderr.

## Change a contract

Start with a small failing example and pick the closest test boundary.

| Change | First check | Then verify |
| --- | --- | --- |
| Parser, state transition or policy | Blood test beside the owning namespace | `make unit` |
| Process, terminal, protocol or file effects | `tests/test_*.py` with a disposable home and loopback provider | `make integration` |
| Event order, thread IDs or SDK options | [Official SDK workflows](../tests/workflows/README.md) | `make sdk` with `MCODE_UPSTREAM` set |
| Observable upstream behavior | [Named cases](../parity/cases.py) and a pinned official capture | `make parity` |

Run `python3 -B parity/run.py --candidate ./mcode --report -` to inspect
the JSON report. Use the [parity guide](parity.md) when adding a case.
Verify the reference twice, explain any normalization and test that an
unrelated mutation fails.
Refresh the snapshot only from the verified official CLI. Keep intentional
differences in the separate [exception manifest](../parity/differences.json).
Update the [feature inventory](coverage.md) with the corresponding test or
source reference and run `make coverage` to validate it. Run `make check`
before handoff and report skipped and failing checks.
