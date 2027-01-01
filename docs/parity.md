# Checking MiniMax Code parity

The suite runs 66 scenarios across 74 CLI invocations. Run these commands from the repository root with a built native `./mcode`. The harness uses Python 3.9+ standard library modules and Git on POSIX. Node and npm are only needed to run the official package live or refresh the snapshot.

```sh
python3 -B -m unittest discover -s parity -v
python3 parity/run.py --candidate ./mcode --report /tmp/miniblood-parity.json
python3 parity/run.py --list
python3 parity/run.py --case session.resume --case tool.read --report -
```

The default comparison uses [the official snapshot](../parity/golden.json) offline. Use `--isolation required` on Linux to require a working Bubblewrap installation. Use `--jobs 1` on a memory-constrained runner. The default per-invocation watchdog is 25 seconds. `--timeout 45` raises it independently of any CLI timeout being tested. A second watchdog bounds each complete executable run based on command count, Git setup, cleanup and parallelism. Override it with `--batch-timeout 180` for a three-minute ceiling per executable. A process timeout is a case error. A batch timeout invalidates the run and exits 2.

The console displays counts and the first few differing paths. `--report -` reserves stdout for JSON. Reports identify the candidate executable and the selected reference observations by SHA-256. A changed binary during a run invalidates the comparison. Each case records commands, normalized expected and actual steps, JSON Pointer differences, capture errors, and provider observations. `notRun` names every omitted scenario when filtering. The matrix below describes additional surfaces outside the suite. A count of matching scenarios only describes the selected contracts.

| Outcome | Meaning |
| --- | --- |
| `match` | The fields selected and normalized for this scenario equal the corresponding reference fields. Extra provider diagnostics may still differ. |
| `improved` | The selected fields of a case with a documented exception now match the original reference. Revisit the exception. |
| `known_difference` | All selected fields equal an explicitly reviewed alternative. The report retains the original differences. |
| `regression` | Unclassified difference, including an unsupported behavior or an additional change in an allowed case. |
| `error` | A CLI timed out, crashed, emitted malformed structured output, exposed the synthetic key, or made an invalid request. |

Exit 0 permits matches, improvements and declared differences. `--strict` makes declared differences fail too. It uses the same selected fields as normal mode. Regressions and capture errors always exit 1. Invalid inputs to the harness, incomplete reference runs, stale snapshots and setup errors exit 2. A CLI returning an expected nonzero status in a negative test is part of the observed contract.

## Reading the reviewed differences

The [reviewed alternatives](../parity/differences.json) describe one exact alternative for the fields checked in each named scenario. The build with `task_append` produced **55 matches and 11 declared differences** across the 66 scenarios. It exited 0 in normal mode and 1 under `--strict`. The 11 cases count separately from matches. Several cases measure the same feature through different CLI paths.

Of the 55 matches, 29 made Chat requests and **26 advertised different tool names** in at least one request during the live comparison with 0.9.4. These 26 matched the fields selected by their individual cases. For example, `tool.read` checks that the provider was offered `read` with the required parameters and received the expected file contents. Other advertised tools can differ. The counts describe specific checks and do not establish full CLI equivalence.

| Category | Cases | What the comparison accepts |
| --- | --- | --- |
| `capability_gap` | `help.root` | Root help omits `login`, `logout`, `update` and `--computer-use`. It includes `session` for history import and extra configuration, workspace, permission and sandbox options. A build missing `session` fails. |
| `capability_gap` | `exec.json`, `exec.standard` | The first provider request advertises the nine native tools listed below. Both cases compare the complete set of names after sorting. The original request order is ignored. |
| `policy_change` | `session.no-latest`, `session.unknown` | The diagnostic explains how to start a fresh session or check the ID, workspace and profile. Exit status, stdout, provider calls and file effects must still match. |
| `policy_change` | `exec.unauthorized` | HTTP 401 keeps the provider ID and status while withholding the upstream message body. The error adds `code: authentication` and sets `retryable` to false. The failed result, unavailable usage and absent answer file are still checked. |
| `policy_change` | `tool.limit` | The port stops before a second billable request. The declared changes cover that request, a discarded text delta, event numbering and corresponding usage. Exit 7, the tool exchange and the terminal limit status remain required. |
| `native_extension` | `help.exec`, `invalid.unknown-option`, `invalid.mode` | Exec help also advertises `-c`, `--plan`, `--plugin` and `--sandbox`. Both error cases still require the upstream diagnostic and exit code. |
| `identity` | `version` | The executable identifies itself as `0.9.4-blood.1`. |

### Tool availability in these fixtures

The native tool list is `edit`, `glob`, `grep`, `ls`, `read`, `task`, `task_append`, `todowrite` and `write`. The native addition is `ls`. Nine upstream names are absent under these specific settings.

- The default noninteractive permission policy withholds `bash`, `mcp_invoke`, `tool_search`, `web_fetch` and `web_search`. The separate `tool.bash` case exercises shell execution with explicit full permission.
- These workspaces have no discovered skills or enabled background jobs. The corresponding absent tools are `skill`, `task_output`, `task_query` and `task_stop`.

Both catalog checks reject a build missing `task_append`. The [delegation tests](../tests/test_delegation.py) separately exercise [follow-ups to completed children](tasks.md#foreground-agents) within the same parent turn.

The JSON report groups accepted cases in `knownDifferencesByCategory`. Each accepted case includes a `category` and `reason` alongside the raw `differences` from the official capture. For command, option, alias and tool arrays, `nameChanges` lists upstream names missing from the observed array and additions to it. When a build drifts, `unexpected` shows how it differs from the reviewed alternative and `unexpectedNameChanges` names missing or added entries relative to that alternative. These lists explain the result. The comparator checks the full normalized arrays. The provider rejects duplicate tool names before sorting.

### Tool catalog diagnostics in the JSON report

The top-level `catalogDiagnostics` object describes additional observations from selected cases with outcome `match`. It never changes `summary`, case outcomes or exit codes. A live run compares `cases[name].observations[step].requests[request].tools` with the corresponding `referenceObservations` entry. Each list contains sorted tool names. A case counts once even if multiple steps or requests differ. This diagnostic ignores request field names and asynchronous token estimates.

| Field | Type and meaning |
| --- | --- |
| `available` | Boolean. True for a live `--reference` run. The offline snapshot omits the extra reference observations. |
| `matchesWithChat` | Integer. Matching scenarios with at least one Chat request, including requests that offered no tools. |
| `differingMatches` | Integer count of those scenarios whose advertised names differ on any request. Null offline. |
| `cases` | Sorted array of those differing scenario names. Null offline. An empty array indicates a live comparison found no differences among the selected matches. |

## Reproduce the upstream run

The source reference is [MiniMax-AI/minimax-code at 17405ed](https://github.com/MiniMax-AI/minimax-code/tree/17405ed74dc78f592f16e0e486ec6330f31879fc). The runnable oracle is the published [@minimax-ai/code 0.9.4](https://www.npmjs.com/package/@minimax-ai/code/v/0.9.4). The version matches the inspected checkout. The package does not establish a Git build identity. The snapshot records the npm tarball integrity and a SHA-256 digest of the installed entry point and JavaScript chunks. The runner verifies the latter before launching any live reference. The original capture used Linux x86-64, Node 24.21.0, npm 11.19.0 and Git 2.53.0.

Install only in disposable storage. This installation step needs network access to the package registry and native dependencies. The CLI runs use a local provider. The example uses a disk-backed cache directory because the npm installation and several simultaneous reference processes can exhaust a small temporary filesystem quota. The same `TMPDIR` override works in offline mode.

```sh
set -eu
mkdir -p "$HOME/.cache"
scratch=$(mktemp -d "$HOME/.cache/miniblood-parity.XXXXXXXX")
export TMPDIR="$scratch"
mkdir "$scratch/home" "$scratch/data"
(
  cd "$scratch"
  export HOME="$scratch/home" npm_config_cache="$scratch/npm-cache"
  npm install --prefix "$scratch/official" --no-fund --no-audit \
    --registry=https://registry.npmjs.org/ --include=optional \
    --ignore-scripts=false @minimax-ai/code@0.9.4
)
ref="$scratch/official/node_modules/.bin/mcode"
version=$(
  cd "$scratch"
  env -i PATH="$PATH" HOME="$scratch/home" MINIMAX_DATA_DIR="$scratch/data" \
    MAVIS_DATA_DIR="$scratch/data" MCODE_OFFLINE=1 MCODE_DISABLE_TELEMETRY=1 \
    "$ref" --version
)
test "$version" = "0.9.4"
python3 parity/run.py --reference "$ref" --candidate ./mcode \
  --isolation required --report "$scratch/live.json"
```

To audit the snapshot, run the reference twice in fresh workspaces and compare the files. Replaying the official executable against the snapshot is a control for fixture drift. These commands reuse `ref` and `scratch`.

```sh
for name in first second; do
  python3 parity/run.py --reference "$ref" --record "$scratch/$name.json" --isolation required
done
cmp "$scratch/first.json" "$scratch/second.json"
cmp parity/golden.json "$scratch/first.json"
python3 parity/run.py --candidate "$ref" --strict --isolation required \
  --report "$scratch/control.json"
```

`--record` requires the full case set and checks the pinned bundle. The [reference checks](../parity/oracle.py) validate exits, diagnostics, provider calls, tool results, concrete workspace changes, task outcomes and usage during both recording and loading. For example, a successful write must put the scripted bytes in `generated.txt` and return the expected success message to the model.

The fixture fingerprint covers the scenarios, provider, capture and normalization code. The separate `APPROVED_CASES_SHA256` in [run.py](../parity/run.py) pins the contents of all normalized observations. The digest covers the `cases` object encoded as UTF-8 JSON with sorted keys, compact separators and literal Unicode. Even a filtered offline run checks the entire snapshot. `--record` prints this digest but never updates the pin. Refresh the pin only after reviewing the diff of two matching official captures against the previous snapshot. Review changes to this pin and to [declared differences](../parity/differences.json) independently.

## What is measured

Each executable gets a fresh temporary home, working directory, data directory and random loopback port per scenario. Steps within a scenario share their own state and run as separate processes. The capture subprocess sets `umask 0077` before creating fixtures or launching either CLI. This keeps profile directories and YAML private even on hosts that default to group-writable files. The harness leaves CLI-created permissions untouched. Testing intentionally unsafe existing profiles or behavior under a permissive umask requires a separate fixture.

The environment is built from an allowlist. It drops caller credentials, profiles, proxy configuration and Git configuration. Background services and telemetry are disabled. The fixture key is supplied through `MCODE_PROVIDER_API_KEY` only during provider addition. Later commands must reload it. Ordinary inference cases seed a synthetic YAML provider. The review cases create a disposable Git repository with a synthetic base commit and staged, unstaged and untracked changes.

On Linux, `--isolation auto` probes Bubblewrap. When available, both the mock and CLI run in private network and PID namespaces with a read-only host filesystem and a writable scratch directory. The default falls back with a warning to environment isolation when unavailable. `--isolation environment` explicitly requests the portable mode. This mode has no OS-level network or filesystem enforcement. Use trusted binaries and choose `required` for the enforced checks. The namespace still exposes readable host files. The harness is designed for ordinary development builds.

An individual timeout kills the command's process group and bounds pipe cleanup. On a portable batch timeout, the runner first signals the capture process. It blocks new launches, kills all tracked CLI process groups and reaps direct children under a shared deadline. The runner gives this cleanup one second before forcibly terminating the batch. A process that creates a separate session of its own can survive portable cleanup. Bubblewrap tears down the private PID namespace when the batch exits.

[The provider](../parity/provider.py) binds only to `127.0.0.1`, verifies a synthetic bearer token, serves HTTP JSON or SSE according to the request, and has no external forwarding path. It can return a tool call, structured answer, review XML or deliberate 401. It sends one content delta to avoid timing-dependent chunk counts. Successful JSON responses report usage. The SSE response includes usage only when `stream_options.include_usage` is true. Each accepted request retains its original invocation and response script. Reads are bounded and handlers finish before the harness snapshots a step. Invalid requests, stalled handlers and late errors cannot silently carry into a later step.

| Surface | Compared automatically | Remaining checks |
| --- | --- | --- |
| CLI | Version, help usage, flags, aliases, commands, malformed arguments, exit codes, stdout and stderr | Shell completion, interactive command availability and exact prose |
| Configuration and provider | Default, overridden and malformed YAML, model selection, streaming compatibility settings, save versus activation, limits, reload, failed activation, list, test, inference and HTTP 401 | Managed accounts, profile migration, other API formats, real network retries and service limits |
| Context | Argument, literal following `--`, stdin, JSON object/string, multiline Unicode, replacement and appended system prompts, project instructions, attachment name and inline-content marker, explicit standard and lightweight modes | Binary media fidelity, large files, context compaction, prompt quality and cache affinity |
| Results and sessions | JSON result fields, ordered JSONL lifecycle, consistent identities, usage, output files, three separate runs using latest and explicit resume, missing sessions | Recovery after interruption, concurrent writers, old-format imports and session pickers |
| Tools | Requested schema requirements, read, write, edit, glob, grep, harmless shell output, round trips, step limit, unoffered lightweight write, catalog names | Permission dialogs, destructive operations, every optional argument, background tasks, programmatic tool calling and sandbox policies |
| Schema and review | Inline and file schemas, typed valid answers, malformed and mismatched answers, pass and line finding, staged, unstaged, untracked and deleted paths, multiple changed ranges, rendered review file | Full JSON Schema vocabulary, invalid review correction, large diffs, renames and subagent review |
| Interactive and integrations | No automated coverage in this suite | TUI rendering and navigation, ACP, SDKs, MCP trust and discovery, plugins, hooks, OAuth, updates and cloud features |

### Normalization boundaries

- Preserve exact text and file contents, including newlines. Help compares the usage line and sorted advertised option, alias and command sets. Commander diagnostics with attached usage keep the error and the same help projection.
- Parse structured stdout strictly. Reject duplicate keys, malformed JSONL, a missing final JSONL newline, non-contiguous sequence numbers, backwards timestamps and inconsistent terminal durations. Object ordering and insignificant JSON whitespace have no effect. Preserve array order in structured stdout, and keep missing fields, nulls and scalar types distinct.
- Replace temporary paths and the exact loopback base URL with placeholders. Alias non-empty run, turn, session, message and review finding IDs by first occurrence across each case. This preserves reuse and divergence. Scripted tool-call IDs remain literal. Normalize valid nonnegative timing values and the provider revision hash, which depends on the ephemeral URL. Leave user output fields intact.
- Compare Chat method, endpoint, bearer validation, model, stream mode, token cap, reasoning effort and schema when present. Accept either `max_tokens` or `max_completion_tokens`. If a request contains both, their values and types must agree or the provider rejects the request. Keep exact `store` and `stream_options` values, including explicit false, null and omitted fields. In `config.compat` upstream omits both fields and reports zero usage. In `exec.unauthorized` usage is unavailable and no answer file should be created.
- Project text parts into turns and strip recognized runtime reminders. Check injected fixture markers in order and by role. Omit stock system prose, dynamic session metadata, tool descriptions and internal reminder wording. Compare sorted tool names in `exec.json`, `exec.standard` and `exec.lightweight`. Tool cases check whether the requested tool is offered and, when present, its sorted required parameter names. The report also records request field names and advertised tools for diagnosis.
- Extract the structured `<review-context>` reminder before stripping prose. Compare role, revision status, response language, each path, Git status and ordered line ranges with kind, side and inclusive endpoints. Only a nonempty `reviewRunId` becomes a placeholder. A filename mention or malformed JSON cannot substitute for the manifest.
- The reference may separately estimate input tokens through `/v1/responses/input_tokens`. Its asynchronous timing and frequency vary. These requests must authenticate and are recorded separately from billable Chat turns. Unknown endpoints fail.
- Compare file additions, modifications and removals under the working directory after every step. Symlinks are inspected without following them. Large files use a length and digest. Git internals, private storage layouts and timestamps are outside this comparison. Separate processes check provider and conversation persistence through public commands.

## Extending the suite

1. Reproduce the behavior on the official CLI in isolation. Add a named scenario in [cases.py](../parity/cases.py), with explicit reference exit, call count and structured status. Use multiple steps for persistence. Add a scripted reply or a synthetic workspace fixture when needed.
2. Expand the reference checks and mutation tests with the fixture. Run two complete `--record` captures in separate scratch paths. Compare them byte-for-byte, inspect the diff for machine paths, credentials and accidental service calls, and justify any new normalization with a mutation test. Update the snapshot and `APPROVED_CASES_SHA256` only from the reviewed official captures.
3. Run the new case live and offline against the candidate. Keep unexplained failures visible and report unsupported surfaces separately. For a manual gap, record both versions, OS, synthetic setup, exact actions, expected and actual observations, and a pass, difference or untested verdict. For example, use the same terminal dimensions and key sequence for TUI checks, or an identical local MCP fixture with trust granted and withheld for discovery checks.
4. Before approving a difference, repeat the measurement and inspect every affected field. In [differences.json](../parity/differences.json), name the case, select a category from the table and give a specific reason. Each ordered change has a `path` beginning with a zero-based step index, an exact `from` value and either an exact `to` value or `"remove": true`. For a new object field, `"from": {"$absent": true}` requires that the field be absent upstream. An existing null fails that precondition. Indices refer to the result of earlier edits. There are no wildcard paths. The version entry is the smallest example.
5. Test the approved variant, a nearby mutation, an unrelated mutation and the original reference. Expect `known_difference`, `regression`, `regression` and `improved` respectively. Verify that `--strict` rejects the approved variant. A stale precondition is a setup failure. When the intended native behavior changes, replace the previous alternative and test the old build as a negative control. Remove a rule when upstream behavior is restored. Never refresh the golden to approve a candidate difference.
