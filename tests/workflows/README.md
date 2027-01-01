# Offline SDK and coding workflows

Use a POSIX host with Git, Python 3.10+ and the Python SDK dependency
`typing_extensions>=4.7` available to that interpreter. The full suite uses
Node 24 (24.2 or newer) for its TypeScript loader and test runner.
Build `./mcode` and supply a clean MiniMax Code Git checkout at
`17405ed74dc78f592f16e0e486ec6330f31879fc`.

```sh
export MCODE_UPSTREAM=/path/to/minimax-code
python3 tests/workflows/run.py
```

`--upstream PATH` overrides the environment variable. Use `--case python`,
`--case typescript`, `--case clamp_edit` or `--case clamp_write` for one check.
For a reference run, pass `--bin /path/to/official/mcode`. The runner prints
the resolved CLI and exits nonzero on any failure. A reference run only
qualifies the fixtures. Run again without `--bin` to verify the native build.

- Both SDKs run from their pinned source directories, without installing or
  building them. Each creates two threads, then resumes the **older** thread
  in a fresh process. The model checks the saved conversation and waits for
  the SDK's first event before responding. Checks cover event order, IDs,
  message deltas, completed items and the final reply.
- Each clamp case copies the two original `examples/clamp` source files into
  a temporary project. The Python SDK drives a real `read` of both files,
  `bash`, an `edit` or `write` repair and another `bash`. The only shell
  command is `node --test --test-reporter=tap clamp.test.mjs`, limited to
  10 seconds. The provider checks each call's parsed arguments and requires
  the matching result immediately afterward. The provider history and the
  completed SDK item must both contain the exact upstream repair message,
  including the overwrite notice for `write`. Only the initial failing
  `bash` may report failure. Both transcripts and the independent runs must
  contain exactly one TAP `# pass` line and one `# fail` line. The counts
  must change from one pass and two failures to three passes and zero
  failures. The test file must stay byte-for-byte unchanged.

Each case creates a private home, workspace and data directory (mode `0700`)
under `TMPDIR` or the system temporary directory. The configuration file
containing the synthetic key has mode `0600`. Child processes receive an
allowlisted environment and a `0077` umask. A Python standard-library server
on `127.0.0.1` answers Chat Completions requests in JSON or SSE. Node uses
the upstream offline guard. A local proxy rejects non-loopback curl requests.

The SDK runner constructs `Model(managed=True)` and wraps each driver in
`with model.invocation():`. It waits up to one second for outstanding requests,
closes stalled sockets and reports late errors before checking the turn.
Other integration tests can use `Model()` to start serving immediately and
call `close()` to drain requests and report any final errors.

Run `python3 -B tests/workflows/test_runner.py -v` for the runner's own
regressions. They check malformed tool histories, missing or failed repairs,
inflated, missing or duplicate TAP counts, late and stalled HTTP bodies,
private permissions and timeout cleanup with a detached process holding the
output pipes. They need no SDK or CLI.
