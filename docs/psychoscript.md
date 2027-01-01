# Native PsychoScript worker

[Programmatic tool calling](ptc.md) starts a separate Blood executable for each
program. The CLI stays usable without the worker.

## Build and verify

Use Blood 0.0.22, its native build tools, Bash, Git, tar and standard Linux
utilities. The CLI also needs the Linux isolation tools described in
[ptc.md](ptc.md). From a trusted checkout, choose an absolute path in a
private directory outside the projects you work on.

```sh
export MCODE_PTC_WORKER="$HOME/.local/lib/miniblood/mcode-psycho"
support/psychoscript/build.sh --check "$MCODE_PTC_WORKER"
python3 -B tests/test_psycho_vm.py -v
```

The helper builds an optimized executable by default. `--dev` selects a
development build. `--check` also runs Blood check, lint and native unit tests.
The helper uses `BLOOD` or `blood` on PATH, with a fallback to
`~/.blood/bin/blood`. It stages the build under `TMPDIR` (default `/var/tmp`),
disables automatic compiler downloads and installs the binary with mode
`0700`. Rebuilding replaces it atomically. Use a real path without symlinks.

The dependency is Anomaly's [pure Blood core at
bd04eeef](https://github.com/anomalyco/psychoscript/tree/bd04eeefa43ec70458a5c8a60fe2dea01a18fd16/blood/psychoscript).
The helper archives that exact Git commit and stages only the core manifest
and sources. Upstream supplies `regex` through an untracked workspace
member. The helper changes its source in the temporary manifest to `.Blood`
and checks the [worker lockfile](../support/psychoscript/package.lock)
before and after compilation. The pinned core works with the CLI's compiler
and `regex` version. The upstream 0.0.23 workspace build also includes host,
CLI and FFI packages, all omitted here.

For a local build, set `PSYCHOSCRIPT_REPO` to a Git clone containing the
pinned commit. The helper reads committed objects and ignores local edits.
For a fully offline build, keep that checkout complete and set
`BLOOD_OFFLINE=1` with the locked `regex` dependency already in Blood's cache.

The [project notice](../NOTICE) identifies the pinned dependencies and links
to Blood's third-party notices. The [Anomaly MIT license](../support/psychoscript/LICENSE.anomaly)
and [Unicode data license](../support/psychoscript/UNICODE-LICENSE.txt) are
included with the worker sources.

## Execution boundary

`ps.run_pure` uses `ps.NoOs`, disables the optional OS-backed standard
library, and receives a custom `ps.Host`. The program is compiled in a
separate in-memory module as a strict async function. The bootstrap removes
the module loader, the raw callback and the input bindings before invoking
that function. It publishes only frozen `inputs`, a frozen catalog of
`read`, `grep`, `glob` and `ls` or a subset, and captured `console` methods.
The guest cannot select a path to load, supply native code or invoke a host
evaluator. The CLI remains responsible for authorization and actual tool I/O.

The worker reads one UTF-8 JSON object terminated by LF with `code`, `inputs`,
`tools`, `computeMs` and `heapBytes`. Each `call` frame carries `name` and
JSON text in `args` and waits for one object. Each `console` frame carries
`line` and waits for one Boolean. A false acknowledgment stops further logs.
One final frame reports `return` with JSON text, `empty`, `error` with a
message, `timeout` or `limit`. Invalid transport input or a disconnected
host stops the worker. The process owns no persistent guest state.

The VM caps the guest heap at 64 MiB and computation at one second of
active time or one million interpreter steps, whichever comes first.
Waiting for tool or console replies pauses the guest clock. The step
limit lets busy promise loops report a timeout before the native arena
exhausts the parent's 256 MiB address space allowance. The parent also
controls the wall deadline and can terminate the process.
PsychoScript uses built-in guards of 10,000
JavaScript call frames and 120 levels of native reentry. It has no stack-byte
setting. Old fixture requests may include the former fixed `stackBytes` value
of 131072 for replay. Proxy and dynamic Function construction, error details
and other JavaScript behavior can differ across engines. See the
[CLI comparison](../tests/ptc_parity/README.md) for the measured surface.
