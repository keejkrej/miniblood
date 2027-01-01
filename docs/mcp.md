# Local MCP tools

The Blood client can discover and call tools on a locally installed MCP server over standard input and output. A server runs as your OS user. Review its executable, arguments, dependencies and environment before enabling it. Full and off permissions also allow the agent to use other powerful tools, including the shell.

## Configure a profile

Edit the selected profile's `config.yaml`. The default directory is `~/.minimax`. With `--profile work` it is `~/.minimax-work`. `MINIMAX_DATA_DIR` can point at a separate profile directory. Use an absolute directory outside the workspace.

```yaml
mcpServers:
  notes:
    type: stdio
    command: /opt/notes/bin/notes-mcp
    args: ["--stdio"]
    env:
      NOTES_FORMAT: plain
    timeout: 5000
    trusted: false
```

Replace the example executable with a local server you have reviewed. Use a single program name or an absolute path. Arguments and environment values are literal strings. There is no shell expansion or command interpolation. Set `enabled: false` to prevent all launches, including a named connection test.

```sh
mcode mcp list
mcode mcp show notes --json
mcode mcp test notes
```

List and show only inspect configuration. Test explicitly starts that one enabled profile server, initializes it and asks for its tools. It never calls a tool or saves an approval. A successful test prints the server's original tool names. Each command accepts `--json`.

For automatic discovery, set `trusted: true` on that entry and choose `--permission full` or `--permission off` for a standard session. For example, a server named `notes` advertising `find.note` exposes `mcp__notes__find_note` to the model. The tool description and input schema go to the provider. Tool arguments go to the server, and its result goes back to the provider. Treat server output as data from that server.

```sh
mcode exec --permission full "Ask the notes MCP server to find the launch checklist."
```

Lightweight, plan, review, ACP, sandboxed and non-delegating turns skip automatic discovery. Smart, ask and read permission modes skip it too. Revoking trust or disabling the server blocks the next invocation.

## Large catalogs

The model receives namespaced functions directly when the catalog fits in 64 tools and 256 KiB. Above either threshold the whole catalog stays local. The model uses two functions for discovery and invocation.

- `tool_search` searches that snapshot without starting any process. It accepts a keyword `query`, a case-insensitive `regex`, or both. Query a full name such as `mcp__notes__find_note` to see its schema or `mcp__notes` to list one server. Use `select:mcp__notes__find_note,mcp__notes__open_note` to request specific tools. Unknown MCP names yield no unrelated results. Exact selection also accepts bare names when unambiguous. Keyword search ranks names, descriptions, parameter names, schema descriptions and enum values with BM25. It recognizes camel-case identifiers and Han characters. A regex filters the indexed text before ranking.
- `mcp_invoke` requires the exact, case-sensitive `tool_name` from the catalog. Pass a JSON object in `arguments` or a string encoding that object in `arguments_json`. Omitting both supplies `{}`. Built-in tools, unknown names, direct calls to deferred tools and recursive gateway calls are rejected.

For example, the model can call `tool_search` with `{"query":"mcp__notes","top_k":5}`. Each hit includes a canonical `name`, `description`, `input_schema` and `score`. Read `next_offset` as the next request's `offset` when more results remain. A schema too large to fit by itself is named in `oversized`. Missing exact names appear in `not_found`.

Given a matching schema, a call to `mcp_invoke` could use the following arguments.

```json
{"tool_name":"mcp__notes__find_note","arguments":{"query":"launch checklist"}}
```

Search reads the catalog from discovery. For valid indirect calls, pre- and post-tool hooks see the canonical tool name and decoded argument object. Every invocation, direct or indirect, rechecks permission, profile trust and the selected launch settings before starting the server. It then verifies the raw tool name and input schema before releasing arguments. Restart discovery after editing the server's command, arguments or environment. The launch comparison checks the resolved executable's file metadata. It cannot detect every change to scripts or dependencies loaded by that executable.

## Configuration boundaries

- The client reads the first available profile settings file in the order `config.yaml`, `config.yml`, `config.json`, `settings.json`. It also reads profile `mcp.json` and `mcp/mcp.json`, even when the active settings file is empty or contains only YAML comments. A malformed settings file blocks discovery. The supported mappings are `mcpServers` and `mcp.servers`. Duplicate server names fail closed. For server names, use 1–80 ASCII letters, digits, dots, underscores or hyphens.
- Keep profile files private. MCP rejects linked configuration files and files writable by the group or other users. On POSIX, `exec` checks the active profile before tightening permissions. For example, a file with mode `0644` becomes `0600`. A group-writable file with mode `0664` blocks startup and keeps its original mode. Review its contents before changing permissions.
- An arbitrary `--config` file can select model settings. It cannot register MCP servers. Project `.mcp.json` entries never become executable. Use `mcode mcp list --project [DIR]` to inspect project names, transports and status without connecting or expanding variables.
- The server starts in the user's home directory, falling back to the profile directory when home is unavailable or in the workspace. The launcher filters relative and workspace directories out of `PATH` and refuses workspace executables. It passes a small set of home, user, locale and temporary-directory variables, plus explicit profile `env` entries. The caller's provider credentials and arbitrary shell environment are not inherited.
- The catalog and CLI summaries exclude launch commands, arguments and environment values. Server stderr is discarded. Protocol errors report the operation and numeric error code where available. A trusted server can itself put sensitive information in its tool definitions or results.

## Protocol and limits

The transport uses newline-delimited UTF-8 JSON-RPC 2.0. It requests MCP 2025-11-25 and accepts 2025-06-18, 2025-03-26 and 2024-11-05 as well. Each operation starts a fresh process, initializes it, sends the initialized notification and follows `tools/list` cursors. It answers pings and declines unsupported server requests. Before `tools/call`, it confirms that the raw tool and advertised input schema still match discovery. Object key order and equivalent decimal spellings can change. Array order and values must match. Duplicate object keys in tool definitions are rejected. The client closes stdin, allows a short EOF shutdown window and aborts the owned process group to clean up remaining processes.

| Limit | Value |
| --- | --- |
| Discovery or connection test | 30 seconds by default, configurable via `MCODE_MCP_STDIO_DISCOVERY_TIMEOUT_MS` |
| Invocation | 120 seconds maximum |
| Profile | 64 servers, 8 MiB per file, 64 KiB per server entry |
| Incoming data per operation | 128 messages, 1 MiB per message, 2 MiB total |
| Tool listing per server | 16 pages, 256 tools |
| Inline definitions | 64 tools, 256 KiB of definitions, 64 bytes per function name |
| Local inventory | 1,024 tools, 2 MiB of definitions |
| Search input | 512 bytes for query, 256 bytes for regex, 64 names per exact selection |
| Search page | 32 KiB of JSON, 5 hits by default or 20 for server listings, `top_k` from 1 to 20. Exact selection requests all selected names within the byte limit. |
| Tool arguments and result | 127 KiB JSON object with unique keys, at most 64 nesting levels, 64 KiB UTF-8 text result |

The per-server `timeout` or `timeoutMs` is a positive integer in milliseconds. It can shorten the operation, as can the remaining run timeout. The discovery deadline is shared across servers. All operations have a 120-second ceiling.

Text and embedded text resources are joined with newlines. Structured JSON is used when there is no text. Links are returned as URIs. Binary resources, images and audio become omission notices. The server validates its tool-specific arguments.

## Comparison with MiniMax Code

This covers the local stdio tool path in the pinned MiniMax Code reference. Differences include explicit per-server trust, a smaller catalog and message budget, fresh processes, and deterministic name allocation within each catalog. Search uses the Blood regex engine and a 4 KiB schema text index per tool. JavaScript regex syntax, Unicode tokenization and sorting at equal scores can differ from MiniMax. Persistent name assignments, connection pooling, plugin tool references, built-in namespaces, full JSON Schema validation, remote HTTP/SSE, OAuth, project approval and execution, plugin servers, prompts and resource browsing are outside this implementation.

Run the checks from the repository root with Blood 0.0.22, Python 3 and curl available.

```sh
blood test src/mcp/mcp_tests.blood
blood build -o mcode
python3 -m unittest discover -s tests -p test_mcp.py -v
```

The tests use disposable profiles, a generated Python stdio fixture and a loopback Chat Completions provider. They compare the provider's tool schemas and returned messages with the actual protocol received by the fixture. They check mode restrictions, canonical hook enforcement, revocation, launch changes, redaction, collisions, schema pagination, deferred search and invocation, failures, deadlines and child cleanup. No installed MCP server, model key or external provider is required.

### Reproduce the ranking comparison

The native `MCP keyword scores` test includes the four-tool fixture and expected scores from MiniMax commit `17405ed74dc78f592f16e0e486ec6330f31879fc`. For an independent check, run this script with Bun from the root of that checkout. It imports the pure search index without starting a model or MCP server. Compare the returned names and scores to the fixture in `src/mcp/mcp_tests.blood`. The test allows a floating-point difference of `1e-8`.

```ts
import { buildIndex } from "./packages/agent-tools/src/mcp-disclosure/search-index.ts"

const schema = {
  type: "object",
  properties: {
    ownerID: { type: "integer", description: "repository owner" },
    state: { type: "string", enum: ["open", "closed"] },
  },
}
const entries = [
  ["listIssues", "List project issues"],
  ["findIssueV2", "Look up one issue"],
  ["archive", "List and close stale issues"],
  ["summary", "查看项目统计"],
].map(([name, description]) => ({
  tool: { def: { name: "mcp__test__" + name, description, schema } },
}))
const index = buildIndex(entries, { maxSchemaTextLen: 4096 })
for (const query of ["List issues", "ownerID", "项目", "issue", "findIssueV2", "open", "archive", "issues issue", "object"]) {
  const hits = index.search({ query, nameBoost: true })
  console.log(query, hits.map(hit => [hit.name, hit.score]))
}
```
