# Programmatic tool calling

With `--ptc`, the model can call `run_code` to read several files, search the
workspace, filter results, and return a small answer in one tool call.
The optional interpreter is the [Blood implementation of PsychoScript](https://github.com/anomalyco/psychoscript/tree/bd04eeefa43ec70458a5c8a60fe2dea01a18fd16/blood).
The CLI uses direct tool calls by default. Ordinary runs and `--no-ptc`
never launch or install this worker.

## Enable it

Use Linux with a working Bubblewrap installation, unprivileged user
namespaces, Bash, util-linux `prlimit` and glibc. The host checks for the
launchers at `/usr/bin/bwrap`, `/usr/bin/prlimit` and `/bin/bash`.
Build the CLI and the separate worker with Blood 0.0.22. The following
commands create a temporary private installation outside the checkout.

```sh
blood build -o mcode
ptc_dir=$(mktemp -d /var/tmp/miniblood-ptc.XXXXXXXX)
support/psychoscript/build.sh --check "$ptc_dir/mcode-psycho"
export MCODE_PTC_WORKER="$ptc_dir/mcode-psycho"
./mcode exec --ptc --permission read "Use run_code to list the five smallest source files by line count."
```

The build script stages a pinned upstream revision and the locked Blood
dependencies. For an offline build, point `PSYCHOSCRIPT_REPO` at a local
Git clone containing the pin and set `BLOOD_OFFLINE=1` with the package
dependencies already cached. A normal prompt never fetches these files.
Node and npm are unnecessary for the native worker.

For a persistent installation, choose a private directory you control
outside any project the agent can edit. Treat the executable as trusted
software. Set `MCODE_PTC_WORKER` to its canonical absolute path.
The host accepts only a regular executable ELF file with a single hard
link, owned by you or root, with no set-ID or group/other write bits.
The build script installs mode 0700. Symlinks, untrusted parent directories
and executables inside the workspace are rejected. There is no search of
the project or `PATH` for a worker and no fallback if isolation fails.

Use PTC with a standard prompt. The CLI rejects it for lightweight mode,
plan mode, review, ACP and an active shell sandbox. The runtime also omits
it in delegated and side conversations and when a pre-tool hook guards
the turn, because that hook cannot intercept individual guest calls.

## Program contract

The model supplies `{code, description, timeout_ms?, inputs?}`. Give a
nonempty description of up to 1,024 characters. `code` is a JavaScript
async function body. `inputs` is a deeply frozen JSON object, empty by
default. For example, with `inputs` set to `{"paths":["a.txt","b.txt"]}`,
a program can return a summary of the files it could read.

```js
const rows = await Promise.all(inputs.paths.map(path => tools.read({path})))
return rows.map((row, i) => row.isError
  ? {path: inputs.paths[i], error: row.error.message}
  : {path: inputs.paths[i], lines: row.data.totalLines, status: row.status})
```

Only four child tools are exposed. They accept the same arguments as the
direct tools and use the same session state, workspace path checks, private
path exclusions and permissions. `Promise.all` works, with the native calls
served in sequence. Even full permission for a direct call does not enable
writes, shell commands, delegation, skills, MCP or nested `run_code` calls
inside a program.

| Child | Structured result in `data` |
| --- | --- |
| `read` | `kind: "text"`, unnumbered `content`, `startLine`, `lineCount`, `totalLines` |
| `glob` | `paths` |
| `grep` | `files`, `matches` with path, line and text, or `counts` with path and count, depending on `output_mode` |
| `ls` | `entries`, with a trailing slash for directories |

Check `status` (`complete`, `truncated` or `failed`) and `isError` before
using a result. `output` holds display text when available. It includes
line numbers for reads. `truncation` reports cuts and, when available,
`hasMore`, `nextOffset` and `offsetUnit`. A full page requested with a
read limit can be complete and still have more lines. A trailing newline
adds an empty final segment to `totalLines`. A limited page excludes the
newline separating it from the next page. A child failure resolves to a
result with `error.code`, `error.message` and `error.toolCallId`. A failed
text read retains only `kind` in `data`.

Return JSON data. Omitting a return produces `No return value.` Cycles,
BigInt, Map and Set are rejected. A promise with no remaining jobs fails
immediately. Console output from `log`, `info`, `warn`, `error` and `debug`
appears before the return in a `<ptc_console>` block.

## Isolation and limits

Blood pins the worker by file descriptor, then starts a fresh process for
each program. A fixed Bash command closes unrelated descriptors and passes
the pinned file to Bubblewrap. No guest values enter command arguments.
The worker runs with private namespaces, no network connection to the
host, a read-only root and no mounted workspace, home, `/proc` or `/dev`.
The only mounted files are the executable and the dynamic loader and C
runtime libraries. The host clears the environment. Bubblewrap can set
`PWD=/` for the new process.

Only PsychoScript compiles the model's source. The program has no direct
filesystem, network, host process, timer or import API. Approved tool
requests go back to Blood over stdin and stdout. The initial JSON line
contains the source, explicit inputs, child names, heap and compute limits.
Credentials, the workspace path, command settings and permissions stay in
the parent. Blood validates tool names, checks permissions, dispatches each
child and requires a clean worker exit after exactly one terminal result.

| Budget | Per program |
| --- | --- |
| Guest heap | 64 MiB |
| Guest computation | 1 second excluding waits on Blood or 1 million interpreter steps, whichever comes first |
| Recursion | PsychoScript guards at 10,000 JavaScript frames and 120 levels of native reentry. There is no separate guest stack byte cap. |
| Process limits | 256 MiB address space, 2 CPU seconds, 64 descriptors, zero file and core dump sizes |
| Wall clock | 120 seconds by default, up to 1 hour, capped by remaining turn time |
| Host watchdog | 5 seconds for setup, execution and protocol work outside native child tools |
| Child calls | 100, including failures. Calls 101–128 receive `PTC_TOOL_CALL_LIMIT_EXCEEDED`. Further attempts stop the program. |
| JSON lines | 1 MiB per line, 16 MiB total in both directions |
| Console and final text | 16 KiB or 256 console messages, 64 KiB overall |

Blood checks deadlines and cancellation during pipe I/O and around child
dispatch. Native tools retain their own limits and cooperative cancellation.
Invalid frames, timeouts and cancellation end the process group. A worker
`limit` response becomes `ptc_bridge_limit`. Return values that fit the
bridge but exceed the final text limit are cut at a UTF-8 boundary with a
notice. Return a smaller summary for intact JSON.

## Verification and parity scope

With the worker installed as above, run these checks from the repository root.

```sh
blood test --engine native src/ptc/ptc_tests.blood
python3 -B tests/test_ptc.py -v
python3 -B tests/ptc_parity/check.py --trusted-native --candidate ./mcode
```

`MCODE_BIN` selects another built CLI for `tests/test_ptc.py`. Its disposable
workspaces and loopback Chat Completions fixture exercise real model requests,
tool replies, host authorization, worker isolation and deadlines. The suite
builds a separate, dependency-free Blood test peer to emit malformed messages
and attempt denied calls. Use `BLOOD_BIN` to select its compiler. Without
`MCODE_PTC_WORKER`, only the default and unavailable-engine checks run.

The [official CLI comparison](../tests/ptc_parity/README.md) checks pinned
MiniMax Code 0.9.4 observations. The source reference is
`17405ed74dc78f592f16e0e486ec6330f31879fc`, particularly
`packages/harness/src/agent-host/runner/ptc/tool-sdk.ts` and
`packages/harness/src/agent-host/execution/ptc/contracts.ts`.

An optional migration check runs the same guest tests against an externally
retained earlier Blood CLI and its installed QuickJS 0.31.0 worker. Set
both `MCODE_PTC_REFERENCE_BIN` and `MCODE_PTC_REFERENCE_WORKER` before
running `tests/test_ptc.py`. The suite checks the older line counts, error
codes and error prefixes explicitly. No QuickJS adapter ships with the CLI.

The native implementation keeps the direct file and search output caps,
exposes `ls` to the guest and denies nested `run_code`. The reference guest
omits `ls` and offers additional tools. PsychoScript diagnostics can differ
from QuickJS. This subset has serialized host dispatch, smaller bridge limits
and no saved scripts, imports, session store, media, return spill files or
separate batch deadline shared by several programs.
