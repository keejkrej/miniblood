# Local Desktop bridges

The native CLI can send one PowerPoint preview request to a task on this machine, or answer a small set of read-only DesktopService requests over its own standard streams. Neither command starts Desktop. On Linux, `mcode app [path]` reports the unsupported platform on stderr and exits 3. Launching the macOS and Windows apps is unimplemented.

## Send one preview request

Use a connection file supplied by the current task. A write request can change the receiving task, so use the read-only `capabilities` action to test a connection.

```sh
./mcode ppt preview --connection "$task_connection" \
  --request '{"schema":"minimax.ppt-preview.capabilities.v1","action":"capabilities"}'
./mcode ppt preview --connection "$task_connection" --input @request.json
./mcode ppt preview --connection "$task_connection" --request - < request.json
```

Supply exactly one of `--request` and `--input`. The client validates the request first. Its schema must be `minimax.ppt-preview.<action>.v1`. Unknown request fields and duplicate keys fail validation.

| Action | Required fields besides schema and action |
| --- | --- |
| `capabilities`, `list`, `status`, `events` | None |
| `start` | `requestId` and one of the three creation modes below |
| `progress`, `cancel` | `requestId`, `artifactId`, `generationId` |
| `publish` | The same three IDs, `baseRevision`, `pptx`, and `pages` |
| `complete` | The same three IDs, `snapshotId`, and `expectedRevision` |

For `start`, supply `artifactKey` to create, `artifactId` and `previousGenerationId` to revise, or `adoptArtifactId`, `expectedGenerationId` and `expectedRevision` to adopt. A publish manifest contains 1–200 pages. Each needs a unique nonblank `pageId`, a unique positive `sourceSlide`, and a `contentState` of `draft` or `ready`. A page may include a title. The client resolves a relative `pptx` lexically against the request file's parent for `@file`, and against the process working directory for inline JSON or stdin. The task opens the deck.

The connection file is JSON with schema `minimax.ppt-preview.connection.v1`, host exactly `127.0.0.1`, an integer port from 1 through 65535, and a 64-character lowercase hexadecimal `token`. The client uses that task token alone. It never searches global credentials, resolves hostnames, follows a redirect, or contacts a proxy. The connection and request files must be regular files and cannot be final-component symlinks. The size limits are 64 KiB for the connection and 256 KiB for the input request, including whitespace.

The client sends one UTF-8 JSON line containing `token` and `request`. It reads the first newline-terminated reply up to 16 MiB, prints only the JSON `result` on success, and exits 1 with a diagnostic on failure. A successful response must contain a result. The bridge suppresses a peer response that repeats the task token. A five-second connect timeout fits within one 35-second deadline for all socket operations. There is no automatic retry. After a timeout, query the original request ID before repeating a write.

## Run a foreground app-server

```sh
./mcode app-server --stdio --workspace "$PWD" --data-dir "$profile_dir"
```

Both directories must exist when explicitly supplied. They default to the CLI workspace and profile. `--foreground` and `--listen stdio://` are also accepted. Use a trusted local client. The process exposes the selected workspace and profile directory during initialization, visible session summaries, and public model metadata. Session titles use the same summary as the CLI session list and may be derived from the first prompt. Choose a disposable profile for experiments.

Send one JSON object per line. Wait for the `initialize` result, send the `initialized` notification, then issue transport requests. This example asks for local health.

```jsonl
{"id":1,"method":"initialize","params":{"protocolVersion":1,"capabilities":{"desktopService":{"transportProtocolVersion":2}}}}
{"method":"initialized"}
{"id":2,"method":"desktopService/transport","params":{"frame":{"type":"request","id":"health","method":"GET","url":"/mavis/health","headers":{}}}}
```

The RPC reply uses the outer ID and returns `{"accepted":true,"requestId":"health"}`. Response notifications use method `desktopService/transport` and carry the inner ID in `params.frame`. Collect the acknowledgment and the notifications independently. A notification request without an outer ID receives only notifications. A successful stream starts with `response-start` at sequence 0, continues with zero or more `stream-chunk` frames, and ends with `stream-done`. Decode each `payload.data` from standard base64 and join the bytes before decoding UTF-8. A `stream-error` ends a failed request. The inner HTTP status determines whether the route succeeded.

Protocol and transport mismatches use codes `-32005` and `-32004`. Reinitialization uses `-32003`, and premature calls use `-32002`. Parse, invalid request, method and params errors use `-32700`, `-32600`, `-32601` and `-32602`. The reader processes partial lines and multiple frames per read, and drains an oversized frame before continuing. EOF finishes the last line and exits.

| Local GET route | Result |
| --- | --- |
| `/mavis/health`, `/mavis/api/version` | Runtime status and local version metadata |
| `/mavis/api/models?sessionId=…` | Enabled models, public limits and selection in camelCase |
| `/minimax-desktop/api/v1/models/list?session_id=…` | Model metadata in snake_case |
| `/minimax-desktop/api/v1/projects` | Current project and an initial page of root sessions if present |
| `/minimax-desktop/api/v1/project/sessions` | Root sessions for the exact `workspace_dir` or `project_key` returned by the project list |
| `/minimax-desktop/api/v1/agent/main/session` | Flat session summaries, also available under agent `mavis` |
| `/minimax-desktop/api/v1/agent/main/session/tree`, `/minimax-desktop/api/v1/sidebar/session/tree` | Root summaries and their direct child summaries |
| `/minimax-desktop/api/v1/session/<id>` | One visible session summary |

The legacy `/archon/api/v1/` prefix maps to `/mavis/api/`. A URL only selects a local route. Its authority never selects a network destination. A project parameter cannot switch the workspace or select a file. The bridge reads this port's native session store and the read-only provider catalog. It omits archived sessions, credentials, configured endpoints, transcripts, plans and tool output. Model queries can select the saved model of a visible session.

Session model keys split at the first slash and the last variant suffix. For example, `custom_provider:demo/family/name#thinking` selects `family/name` and reports `thinking` separately. A saved logical `minimax/…` key follows the profile's MiniMax source. With a configured API-key source, both model routes return the logical `minimax` ID. An explicitly saved native `minimax_api/…` binding stays direct. Managed model defaults and account state are unavailable. The local advisor flag is disabled.

On POSIX, the active profile must be a regular file with one link and no group or world write bits. Reading a mode-0644 profile leaves its permissions intact. An unsafe or malformed profile produces a generic model-query error without echoing paths or config content.

Session pages use descending update and creation times with ascending session ID as the tie-breaker. Pass `next_cursor` back as `cursor`. Flat lists also accept `offset`. The default `limit` is 50 with a maximum of 200. Project previews use `session_limit` (default 5), `has_more_sessions` and `next_session_cursor`. For `main` or `mavis`, a zero preview limit returns the project count with no session rows. A different `agent_name` returns no projects.

Limits include 16 MiB per JSON line and response body, a nesting depth of 64, 4096-byte string IDs, 256-byte transport methods, 16384-byte URLs, 256 headers and 64 KiB decoded response chunks. Model entries have an 8 MiB aggregate budget. Stream windows and credit grants accept 1–256. The upstream host applies credits to long-lived SSE responses. This implementation serves finite responses serially. It validates and acknowledges credit and abort frames for completed IDs. It has no SSE streams or in-flight cancellation.

## Check the contracts

The public [transport types](https://github.com/MiniMax-AI/minimax-code/tree/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/shared/src/runtime-transport) and [host routing](https://github.com/MiniMax-AI/minimax-code/tree/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/local-runtime/src/transport) describe framing. Published `@minimax-ai/code@0.9.4` supplies the observable CLI behavior. The [bridge tests](../tests/test_bridge.py) are independent of the [larger parity suite](parity.md).

From the repository root with a built native `./mcode`, run the Blood validation tests and the POSIX CLI tests. The slow option adds a real idle-socket deadline test.

```sh
blood test --dev src/bridge/bridge_tests.blood
python3 -B tests/test_bridge.py -v
MCODE_BRIDGE_SLOW=1 python3 -B tests/test_bridge.py NativeTests.test_idle_task_deadline
```

To replay the same shared cases on Linux, use the disposable published package from the [parity setup](parity.md#reproduce-the-upstream-run) and keep `ref` pointing at `node_modules/.bin/mcode`. Resolving that symlink to `cli.js` can change PPT output. Run only `ContractTests` on the reference. This example uses Bubblewrap with private networking and PID namespaces. The reference package, Node and checkout must be readable. The host filesystem remains readable in this example.

```sh
bridge_tmp=$(mktemp -d /var/tmp/miniblood-bridge.XXXXXXXX)
bwrap --die-with-parent --unshare-net --unshare-pid --ro-bind / / \
  --dev /dev --proc /proc --bind "$bridge_tmp" "$bridge_tmp" \
  -- env TMPDIR="$bridge_tmp" MCODE_BIN="$ref" python3 -B tests/test_bridge.py ContractTests -v
rmdir "$bridge_tmp"
```

Each case creates a new temporary home, profile, and workspace and supplies an allowlisted child environment. The PPT peer is a synthetic loopback listener. Shared cases send all nine actions, including each of the three start modes. They check the 256 KiB boundary using files and stdin, and exchange a 200-page manifest for a fragmented 1.5 MB reply. The tests compare the outgoing JSON line, stdout, stderr, exit status, protocol errors, acknowledgment, contiguous frame sequence, decoded payloads and a fixture model's public metadata. Generated IDs, server build versions, chunk boundaries, unrelated capabilities and the rest of the managed catalog can differ. The native-only cases verify bounded input, read-only file contents and modes, local paging with synthetic session records, workspace exclusion, failure handling and absence of forwarding.

Deliberate differences include stricter file, duplicate-key and size checks, token-echo rejection and explicit failure on a missing PPT result. The tests cover Linux without a live Desktop. They do not establish GUI compatibility, macOS or Windows behavior, every upstream error string, or equivalence with the upstream SQLite session store. There is no daemon, proxy, SSH launcher, HTTP listener, raw binary channel, history replay, OAuth, billing, credential transfer, file browser, session mutation or inference route.
