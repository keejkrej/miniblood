# User hooks

A hook is a local command you choose to run at a particular point in a turn.
Hooks are off by default. They run synchronously under your account with the
workspace as the current directory. They can read files, write files and use
the network, including when the agent itself has read-only permission. Only
enable commands you trust.

## Configure a profile

Create `hooks.json` in the active user data directory. The default path is
`~/.minimax/hooks.json`. A named profile uses `~/.minimax-<profile>/hooks.json`.
`MINIMAX_DATA_DIR` or `MAVIS_DATA_DIR` can override the directory. An
explicit `--config` file does not change the hook source.

Keep this directory outside your workspace. Use an absolute path without
symlinks. You must own the directory and file. Neither may be writable by
other users or groups. A regular file with one hard link is required. For
the default profile, the following commands prepare a private file without
overwriting its contents.

```sh
mkdir -p "$HOME/.minimax"
chmod 700 "$HOME/.minimax"
touch "$HOME/.minimax/hooks.json"
chmod 600 "$HOME/.minimax/hooks.json"
```

To block the built-in write and edit tools, put this JSON in the file.

```json
{
  "enabled": true,
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "write|edit",
        "hooks": [
          {
            "enabled": true,
            "type": "command",
            "command": "echo 'This workspace is under review.' >&2; exit 2",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

Set the top-level `enabled` to `false` to turn off all hooks. Individual
handlers and groups are enabled by default and can also use `enabled: false`.
The host reads the file once at the beginning of each eligible turn.
It ignores hooks supplied by the workspace, a plugin, a model or a project
configuration file. An unsafe, unreadable, malformed or oversized file is
ignored. Every event must contain an array of groups, and each group must
contain a `hooks` array. A malformed group disables the entire file.
Check your configuration before relying on a denial.

The host records the workspace directory identity before the first hook. It
reopens the directory without following symlinks before each command and
launches it from that verified directory descriptor using Linux procfs. If
the path now points to another directory or the identity cannot be checked,
the command does not run. A matching prompt or pre-tool guard then blocks
the operation.

## Input and matching

Each command receives one line of JSON on standard input. Common fields are
`hook_event_name`, `cwd`, `session_id`, `turn_id`, `prompt_id`, `model`, `permission_mode`
and `effort` when available. `transcript_path` is null. The command comes
from the profile. Prompt text and tool arguments are never interpolated
into it. Parse the JSON as data in your handler.

| Event | Match against | Additional fields | Effect |
| --- | --- | --- | --- |
| `SessionStart` | `source` | `source`, either `startup` or `resume` | Adds instructions for the turn |
| `UserPromptSubmit` | Always | `prompt` | Can block the prompt before a model request |
| `PreToolUse` | Canonical tool name | `tool_name`, `tool_input`, `tool_use_id` | Can deny the operation |
| `PostToolUse` | Canonical tool name | The same fields plus `tool_response` with `content` and `isError` | Adds feedback to the tool reply |
| `Stop` | Always | `last_assistant_message`, `stop_hook_active` | Can ask for one follow-up answer within the turn budget |

Use an exact, case-sensitive name or separate alternatives with a comma or
a vertical bar. Omit the matcher or use `*` to match all names. An explicit
empty, whitespace-only or non-string matcher skips the registration.
Omit `async` or set it to the boolean `false`. Other `async` values
and registrations using `asyncRewake` are skipped. There is no regular expression evaluation.
A pre-tool denial skips the tool and its post-tool event.

## Returning a decision

An empty successful response leaves the turn unchanged. Plain text on
standard output adds context for `SessionStart` and `UserPromptSubmit`.
A hook can instead print a JSON object and exit successfully.

```json
{
  "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "permissionDecision": "deny",
    "permissionDecisionReason": "Finish the review first."
  },
  "systemMessage": "A local review rule applied."
}
```

- Use `{"decision":"block","reason":"Finish the review first."}`,
  `{"continue":false,"stopReason":"Finish the review first."}`, or exit
  with code 2 and a reason on standard error. These deny a prompt or tool.
  On `PostToolUse` or `Stop`, the reason becomes feedback. A handler
  cannot undo an operation that has already run.
- A pre-tool handler can also return `permissionDecision: "deny"` as
  shown above. A handler cannot grant access, rewrite tool inputs, substitute
  outputs or override the agent's permission checks.
- `additionalContext` adds model-visible feedback. Put it at the top level
  or inside `hookSpecificOutput`. Prompt and session guidance is scoped to
  the turn. Tool feedback, denial reasons and follow-up prompts can become
  part of the conversation history. Keep private data out of these fields
  and out of the standard error of any command that exits with code 2.
- `systemMessage` is a sanitized terminal notice for interactive sessions.
  It is omitted from headless output, model requests and saved transcripts.
- If a registered prompt or pre-tool guard times out, fails to run, exits
  with another nonzero status, returns malformed structured output or
  exceeds a size limit, the host blocks the operation with a generic reason.
  This includes unknown fields, unsupported decision values and incorrect
  types such as `"continue": "false"`. Use the JSON boolean `false`.
  Reason, context and display fields from an invalid decision are discarded.
  Other events ignore these failures. Internal error output stays private.

## Limits and safety

The profile may contain up to 64 valid handlers and at most 256 KiB of JSON.
A larger profile is ignored. Use integer timeouts from 1 to 10 seconds. The
default is 5 seconds. Each event shares a 15-second budget across matching
handlers, further limited by the turn deadline. Input is capped at 1 MiB.
Combined standard output and error are capped at 64 KiB per command. The
host stops the command's process group at the end of the invocation.

Commands run through `/bin/sh -c` with a fixed executable search path.
The environment allows `HOME`, `USER`, `LOGNAME`, `LANG`, `LC_CTYPE` and `TZ`,
sets `TERM=dumb`, and supplies the workspace and profile paths through
`MINIMAX_PROJECT_DIR`, `CLAUDE_PROJECT_DIR`, `CODEX_PROJECT_DIR`, `MINIMAX_HOOKS_DIR`
and `MINIMAX_HOOKS_DATA`. Provider keys and shell startup variables are
excluded. A trusted command still has access to your account's files. Keep
hook executables outside writable workspaces and use absolute paths.

Hooks run in regular interactive and headless turns. Lightweight mode,
planning, review, ACP, subagents, side conversations and sandboxed turns
skip hooks. An active pre-tool guard suppresses delegation and programmatic
tool calling (PTC). Deferred MCP calls remain available where permitted.
Their hooks match the concrete MCP tool name and receive its decoded
arguments, including when invoked through `mcp_invoke`.
A hook on `write` can only control that named tool. Other tools,
especially unrestricted shell commands enabled by `full` or `off`, can
change files independently. Use workspace permissions and operating system
isolation for stronger restrictions.
