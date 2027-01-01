# Compare programmatic tool calling

This optional suite sends 12 JavaScript programs through one real `mcode exec --ptc` turn. A loopback model sends one `run_code` call per completion, then checks the result in the next request. It checks every replayed call’s ID, arguments, result pairing and order. The CLI must complete 13 requests, exit successfully, emit no diagnostics and leave the workspace unchanged.

## Run

Build the CLI and install the [PsychoScript worker](../../docs/ptc.md) outside the workspace. Run from the project root with Python 3 on x86-64 or AArch64 Linux with Bubblewrap and Landlock ABI 4 or newer. Set `MCODE_PTC_WORKER` to the installed absolute path, or pass `--worker`. The default check uses [captured outputs](reference.json) and needs neither npm nor external network access.

```sh
python3 -B tests/ptc_parity/check.py --trusted-native --candidate ./mcode --report /var/tmp/ptc-report.json
python3 -B -m unittest discover -s tests/ptc_parity -v
```

Add `--reference /absolute/path/to/official/mcode` to run MiniMax Code 0.9.4 before the candidate. Follow the [reference installation instructions](../../docs/parity.md). The runner verifies the CLI bundle, worker JavaScript, WASM and tools launcher.

Each run gets a private scratch profile, a synthetic credential and a provider bound to `127.0.0.1`. The official CLI runs inside a loopback-only Bubblewrap namespace with read-only host files. The native worker creates its own sandbox and checks the host owner's identity, which can fail in a nested user namespace. Use `--trusted-native` only with a trusted CLI and worker. The native CLI retains normal filesystem access. Its curl proxy directs non-loopback HTTP requests to the rejecting fixture. A Landlock rule also restricts TCP connections to the fixture's port and verifies that a second local port is blocked. This rule controls TCP ports only. It does not isolate IP addresses, UDP or local sockets. A failed guard stops the check.

## Interpret results

The report has **15 observations**. Twelve cover console and JSON values, concurrent read and grep calls, pagination, search, available globals, VM reset, no return value, child tool availability, a missing file, a thrown error, an unknown tool and invalid syntax. The remaining three cover the model-facing tool names, the `run_code` parameter schema and the final JSON result including token usage.

The checks compare JSON values structurally. They retain array order, missing keys, Boolean types, Unicode and literal newlines. Console, warnings and diagnostics are compared as text. Only schema field descriptions, timing and generated identifiers, and the temporary path in the reference missing-file error are excluded or normalized. Repeated child IDs must agree. The guest catalog probes selected member names and never executes a write, shell command or nested program. This suite does not measure speed, all JavaScript features, prompt prose or tool concurrency.

[Declared differences](differences.json) specify an exact native value and a reason per observation. Any other difference exits 1. `--strict` also exits 1 for declared differences. `improved` means a case with a declared alternative matched the reference exactly. Setup or capture errors exit 2. The mutation tests verify that dropped results, mismatched IDs, altered data, unsafe extra capabilities and changed captures fail.

## Refresh deliberately

Run the following with `ref` set to the absolute path of the pinned official executable. Compare two independent captures, verify their contents against the programs in [probe.py](probe.py), and only then replace [reference.json](reference.json) and update `REFERENCE_SHA` in [check.py](check.py). The digest includes the probe source hash. Review the declared differences independently.

```sh
scratch=$(mktemp -d)
python3 -B tests/ptc_parity/check.py --reference "$ref" --record "$scratch/a.json"
python3 -B tests/ptc_parity/check.py --reference "$ref" --record "$scratch/b.json"
cmp "$scratch/a.json" "$scratch/b.json"
env -u MCODE_PTC_WORKER python3 -B tests/ptc_parity/check.py --candidate "$ref" --strict
```
