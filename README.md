# Miniblood

Miniblood is an independent native [Blood](https://github.com/anomalyco/blood) port of
[MiniMax Code 0.9.4 at 17405ed](https://github.com/MiniMax-AI/minimax-code/tree/17405ed74dc78f592f16e0e486ec6330f31879fc).
Run `mcode` in a terminal, from scripts or through the Agent Client Protocol
(ACP). The port is incomplete. See the [feature inventory](docs/coverage.md)
and [check parity](#check-parity) against the published CLI.

## Build and try it offline

On x86-64 Linux, install [Blood 0.0.22](https://github.com/anomalyco/blood/releases/tag/v0.0.22),
Clang, GNU Make, Git, curl and Bash. Checks use Python 3.10+ and loopback
networking. Ordinary CLI runs need neither Node nor an upstream installation.
On a new machine, run `~/.blood/bin/blood pkg fetch` once with network access
to cache the dependencies in [package.lock](package.lock).

```sh
export PATH="$HOME/.blood/bin:$PATH"
blood --version
blood pkg fetch --offline
blood check
make build
./mcode --version
./mcode exec --help
sh scripts/check-env.sh python3 -B parity/run.py \
  --case exec.text --case tool.read --case session.resume
```

The first `blood check` accepts the new compiler store head. Run it before
using `--frozen` in a fresh store.
Make prefers `~/.blood/bin/blood` and detects `clang-21`. Override either with
`make build BLOOD=blood BLOOD_CC=clang-21`.
`./mcode` selects the local binary even if MiniMax Code is already installed.
The last command checks a saved answer, a file read and a resumed conversation
using a scripted server on `127.0.0.1`, disposable profiles and synthetic keys.
Add `--report -` to inspect requests and results.

## Browser sign-in through a launcher

The native binary can use an external MiniMax OAuth helper. The launcher
handles browser sign-in, sign-out and refresh. Set `MINIBLOOD_OAUTH_HELPER`
to the absolute path of a trusted executable and select
`minimaxModelSource: token_plan` in the profile. For each model request the
binary passes the helper one argument, `cn` or `en`. The helper must write
only a short-lived access token to stdout and exit successfully. Keep
refresh tokens in the helper's credential store. The binary sends the bearer
token only to the matching MiniMax Code messages endpoint and ignores
saved provider URLs and headers for this route.

The repository does not bundle an OAuth helper. Running `./mcode login`
directly is unsupported. An API key remains sufficient for direct API access.

## Media and Space

The optional [managed tools worker](support/managed/README.md) adds the
17 MiniMax media tools and 12 Space tools to a managed account session.
In an interactive terminal, ask the agent to list your voices, check your
Space quota, or generate an image in a workspace file. In the default
`smart` mode, review the arguments and approve each call individually.
Generation can use account credits. Input files may be uploaded to MiniMax.

## Bring your own key

**These examples send requests to a real provider and can incur charges.**
Keep secrets in your environment. For MiniMax, export `MINIMAX_API_KEY` from
your secret manager. This one-shot example uses an empty profile, skips
workspace context and tools, and leaves no resumable session.

```sh
(
  set -eu
  umask 077
  : "${MINIMAX_API_KEY:?Export a MiniMax API key first}"
  data=$(mktemp -d)
  trap 'rm -rf -- "$data"' EXIT
  export MINIMAX_DATA_DIR="$data"
  unset MINIMAX_BASE_URL MINIMAX_API_BASE_URL MINIMAX_PROFILE
  ./mcode exec --mode lightweight --model minimax_api/MiniMax-M3.1-Flash \
    --timeout 30s 'Reply with a short greeting.'
)
```

For Chat Completions, export `MCODE_PROVIDER_API_KEY`. Set `MODEL_URL` to the
trusted API base URL including any `/v1` suffix and `MODEL_ID` to a supported
model. This runs a connection test and two turns in a disposable workspace.

```sh
(
  set -eu
  umask 077
  demo=$(mktemp -d)
  trap 'rm -rf -- "$demo"' EXIT
  export HOME="$demo"
  unset MINIMAX_DATA_DIR MAVIS_DATA_DIR
  mkdir "$demo/project"
  ./mcode --profile lab provider add --name lab --api-format openai-completions \
    --base-url "$MODEL_URL" --model "$MODEL_ID" --reference --use
  ./mcode --profile lab exec --cwd "$demo/project" --config ../.minimax-lab/config.yaml \
    --permission read --output-format json 'Remember the word orchid.'
  printf '%s\n' 'What word did I choose?' | ./mcode --profile lab exec \
    --cwd "$demo/project" --permission read --continue --input - --output-format stream-json
)
```

`--reference` saves the variable name. Keep the variable exported. Without
this flag, `provider add` writes the key in plaintext. `--use` sends a test
prompt before saving and selecting the first model. See `./mcode provider --help`
for formats including Anthropic Messages, OpenAI Responses and Google Generative AI.

## Work in a project

The default `~/.minimax` may already belong to MiniMax Code. For persistent
use, choose a separate `--profile lab` (`~/.minimax-lab`) or point
`MINIMAX_DATA_DIR` at a private absolute directory outside the workspace.
A data directory override normally takes precedence over the profile name.
Use `umask 077` when creating files by hand. Miniblood refuses an active
profile config that other users can write.
`--config run.yaml` reads YAML or JSON relative to `--cwd`. Sessions, hooks
and MCP still use the profile. Provider mutations reject `--config`.
If the file passed to `--config` is a symbolic link, inference can follow it
but the read-only `/doctor` and `/config` commands refuse it. Pass the
target file directly to inspect it.

| Task | Usage |
| --- | --- |
| Chat | Start `./mcode --profile lab --permission ask` with a configured profile. Try `/help`, `/sessions`, `/plan`, `/review` and `/exit`. |
| Check setup | In the terminal, use `/config` to see the effective configuration or `/doctor` to diagnose local configuration problems. Neither command contacts the provider. |
| Script | `exec` prints text. `--output-format json` gives a result with `sessionId`, status, output and usage. `stream-json` emits one event per line. Check the exit code. |
| Capture an answer | `-o PATH` replaces a file with the successful answer. `--output-schema` checks structured results against a supported subset of JSON Schema. |
| Resume | Use `--continue` for the latest session or `--session ID` for a specific one in the same workspace and profile. Standard sessions keep prompts, replies and tool results under `miniblood/sessions` in the data directory, separately from upstream. |
| [Import history](docs/migration.md) | `./mcode --profile lab session import messages.jsonl --json` copies a trusted, completed MiniMax v2 conversation to a new session in this workspace. Import runs offline and transfers no approvals or provider settings. Resuming sends the history to your provider. |
| Review changes | `exec review` inspects staged, unstaged and untracked Git changes. The model gets bounded patches for tracked changes and paths and line ranges for untracked files. It can request file contents. |
| Connect an editor | Launch `./mcode acp --profile lab` over stdio. ACP defaults to read-only. `--permission ask` requests host approval for writes and edits. Shell and MCP tools stay disabled. |
| Embed the CLI | Set the official Python or TypeScript SDK's `bin` option to the absolute path of this binary. See the [SDK workflows](tests/workflows/README.md). |

### Permissions and extensions

**The default `smart` policy permits workspace edits.** It prompts for Bash
in a terminal and withholds Bash in headless mode. `ask` prompts for edits
and shell commands in the terminal. `read` and `--plan` restrict built-in tools
to inspection. Both `full` and `off` permit unprompted shell commands.
[Linux shell isolation](docs/sandbox.md) is a separate opt-in setting.
Read-only tools can still send project data to the chosen provider. Sessions
and explicit output files can still be written.

- [Local skills](docs/skills.md) and [plugin packages](docs/plugins.md) add
  model context. `./mcode plugin list` shows installed packages.
  [Profile hooks](docs/hooks.md) can run local commands as your user even with
  `--permission read`. Only enable hooks you trust.
- The [`task` tool](docs/tasks.md) runs a bounded foreground agent.
  During the same turn, the model can use `task_append` to follow up with
  a child that completed successfully. Follow-ups share the four-call
  limit with new tasks and advisor requests.
  `--advisor provider/model` can share conversation history with another
  model and incur extra charges. Background Bash commands require both
  shell permission and an active Linux sandbox.
- In the terminal, `--bunny` enables [local task spaces and working state](docs/bunny.md).
  Use `/space` to list spaces or `/space NAME` to select one.
- Automatic [stdio MCP discovery](docs/mcp.md) and [web tools](docs/web.md) require
  `full` or `off` without a sandbox. MCP servers also need profile trust.
  `MCODE_WEB_ORIGINS` allows fetches from specified origins and
  `MCODE_SEARCH_URL` selects a SearXNG search endpoint.

### Optional PsychoScript worker

With `--ptc`, the model can use [`run_code`](docs/ptc.md) to combine read-only
tools in a JavaScript program. A separate [Blood worker](docs/psychoscript.md)
limits each program to one second of active execution or 1,000,000
interpreter steps, whichever comes first.
Install tar, Bubblewrap and util-linux. The host needs Linux
user namespaces, `/usr/bin/bwrap` and `/usr/bin/prlimit`. The comparison
also needs Landlock ABI 4 or newer.

This example fetches the [pinned PsychoScript revision](https://github.com/anomalyco/psychoscript/tree/bd04eeefa43ec70458a5c8a60fe2dea01a18fd16),
builds and compares a temporary worker, then removes it.

```sh
(
  set -eu
  worker_dir=$(mktemp -d)
  trap 'rm -rf -- "$worker_dir"' EXIT
  export MCODE_PTC_WORKER="$worker_dir/mcode-psycho"
  make ptc ptc-parity
)
```

For an offline installation, set `psycho` to a local clone containing that
commit and `worker` to a new absolute path in a private directory outside
the workspace. `make ptc` replaces that file with a mode `0700` executable.

```sh
BLOOD_OFFLINE=1 PSYCHOSCRIPT_REPO="$psycho" MCODE_PTC_WORKER="$worker" \
  make ptc ptc-parity
```

Export `MCODE_PTC_WORKER="$worker"` to use `--ptc` in later sessions.
The comparison passes `--trusted-native` for the locally built CLI. The
worker still runs inside Bubblewrap.

## Check parity

Run `make check` for the offline suite or `make check BUILD_FLAGS=--release`
to test an optimized build. Set `BLOOD_DB` to an absolute path for a separate
compiler store. The checks use disposable profiles and report skipped tests.
When running tests directly, use `umask 077` as the Make targets do.

| Target | What it checks |
| --- | --- |
| `make unit` or `make test` | Native Blood tests with cached verdicts disabled |
| `make integration` | Python discovery against the local binary and tests of the offline harnesses |
| `make coverage` | [Feature inventory](docs/coverage.md), upstream declarations and evidence links, optionally against `MCODE_UPSTREAM` |
| `make sdk MCODE_UPSTREAM=/path/to/minimax-code` | Official Python and TypeScript SDKs, streaming, thread resume and real edits to a disposable example |
| `make ptc-parity` | [Programmatic tool comparison](tests/ptc_parity/README.md) with Bubblewrap and `MCODE_PTC_WORKER` set |
| `make parity` | Harness tests and comparison with the [official CLI snapshot](parity/golden.json) |
| `make parity-strict` | Same comparison, with documented differences treated as failures |

The SDKs need a clean [pinned checkout](https://github.com/MiniMax-AI/minimax-code/tree/17405ed74dc78f592f16e0e486ec6330f31879fc),
Node 24.2+ from the 24.x line and `typing_extensions>=4.7`. Use
`PYTHON=/path/to/venv/bin/python` for a virtual environment. Set `upstream`
to that checkout and `worker` to the installed worker to include both SDKs,
the source inventory and PsychoScript tests in an optimized check.

```sh
MCODE_UPSTREAM="$upstream" MCODE_PTC_WORKER="$worker" make check BUILD_FLAGS=--release
```

The [check wrapper](scripts/check-env.sh) clears credentials, profiles and
the two opt-ins below. To run these tests, set the variables after the reset.
Point `official` to the [pinned published CLI](docs/parity.md#reproduce-the-upstream-run)
to import a fresh conversation from a loopback model. The bridge test
waits for the actual 35-second timeout.

```sh
sh scripts/check-env.sh env MCODE_UPSTREAM="$upstream" MCODE_OFFICIAL_BIN="$official" \
  python3 -B tests/test_migration.py -v Migration.test_published_cli
sh scripts/check-env.sh env MCODE_BRIDGE_SLOW=1 \
  python3 -B tests/test_bridge.py -v NativeTests.test_idle_task_deadline
```

### Inspect differences

```sh
python3 -B parity/run.py --list
python3 -B parity/run.py --case session.resume --report -
python3 -B parity/run.py --candidate ./mcode --report -
```

The runner compares process exits, stdout and stderr, ordered events, provider
requests and workspace changes against captures from `@minimax-ai/code@0.9.4`.
Normal mode accepts matches, restored upstream behavior (`improved`) and
exact [reviewed exceptions](parity/differences.json). They cover version
and help output, session and authentication errors, tool availability
and the step limit. A new difference in an excepted case still fails.
Regressions and capture errors always return nonzero, including in `make check`.
Use `--isolation required` to require Bubblewrap. Automatic mode warns and
falls back to environment isolation when unavailable.

The [parity guide](docs/parity.md) explains the live reference, snapshot
refresh and normalization. Separate tests exercise the terminal, ACP and
[programmatic tools](tests/ptc_parity/README.md).

## Known limits

Browser sign-in requires an external launcher and helper. Media and Space
require the optional worker and account access. Automatic updates are unavailable.
The [Desktop bridges](docs/bridge.md) support read-only `app-server` queries
and local `ppt preview` requests. The desktop app itself is outside the port.
Live model quality, service reliability and other operating systems remain
unverified.

See [architecture and development](docs/architecture.md), the [MIT license](LICENSE)
and [upstream attribution](NOTICE).
