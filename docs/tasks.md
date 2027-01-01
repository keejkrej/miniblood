# Child agents, advisors and background commands

These tools have separate lifetimes. A child agent completes a bounded assignment before the parent continues. The advisor reviews a quoted conversation. A sandboxed Bash command can keep running while the model does other work.

## Foreground agents

The model can call `task` in a standard coding turn. A child gets a fresh session, the current workspace and the supplied prompt. Include all the context needed to complete the assignment.

```json
{
  "agent_name": "verifier",
  "description": "Check the parser changes",
  "prompt": "Review src/parser.ts against the documented syntax. Cite the relevant lines and give one verdict."
}
```

| Agent | Access |
| --- | --- |
| `explore` | Read-only investigation |
| `verifier` | Read-only review, with one optional `VERDICT: PASS`, `VERDICT: FAIL` or `VERDICT: PARTIAL` |
| `worker` | Inherits the parent's authorization. A child cannot obtain interactive approval, so `ask` becomes read-only. |

Titles accept 1–50 Unicode characters after whitespace normalization. Optional `model` selects an exact `provider/model` on the parent's provider and endpoint. Optional `effort` must be supported by that model. A child cannot change credentials, use MCP or delegate again. Omit `run_in_background` or set it to `false`. A request for an asynchronous agent returns `TASK_BACKGROUND_OUTPUT_UNAVAILABLE`.

Each parent turn allows up to four calls across `task`, `task_append` and `advisor`. A new child launched by a Bunny assignment counts toward the same limit. Each child round has up to eight model steps and 120 seconds, subject to the time and steps left in the parent turn. The runtime reserves a parent step for synthesis. Compacting the history preserves the number of steps already used. The main conversation's token usage covers its own model responses.

The parent receives `<task_result>` or `<task_error>` with the run status, agent name, observations and bounded final text. Only a successful verifier can supply a model verdict. Conflicting or malformed verdicts are reported as missing. File observations cover successful native writes and edits. The list can miss shell and external changes.

### Follow up with a child

Use `task_append` after a successful foreground `task` in the same parent turn. Copy the `task_id` from the result and send nonblank `content` up to 256 KiB.

```json
{
  "task_id": "task-<id from the result>",
  "content": "Which parser case would you add to the regression tests?"
}
```

The child keeps its own conversation, file versions, role and resolved model. It receives no additional parent history. A follow-up waits for completion and returns an `activated` receipt followed by the new result or error. File observations and the verdict cover that round. Each round has a new task ID. Earlier IDs for the same child continue its latest history.

Failed rounds retire the child's handles. All handles expire when the parent turn ends, including when a session is saved and resumed later. Shell jobs and Bunny assignments have separate lifecycles. This implementation cannot steer a running child or continue one in a later parent turn.

## Advisor

Select an advisor explicitly, for example with `--advisor review/critic` when that model is configured. Use `--advisor off` to disable it. The terminal also accepts `/advisor`, `/advisor provider/model` and `/advisor off`.

The model can call `advisor` with an optional string `question`. This shares a bounded text transcript with the selected provider, which may be different from the primary provider. The transcript includes visible prompts, replies, tool calls and tool results. Hidden reasoning and the generated system prompt stay out. Images are represented by placeholders.

The binding is resolved before the first tool call. A consultation makes one request with tools disabled. An unavailable or failed advisor returns a local tool error and the parent can continue. Separate consultation facts include the outcome, model, provider, duration and token counts.

Agent and advisor calls are unavailable in plan, review, lightweight, side-conversation, ACP and sandboxed turns. A policy hook that needs to check individual tool actions can also disable delegation.

## Sandboxed background Bash

This mode requires a working Linux Bubblewrap installation at `/usr/bin/bwrap`. Choose `--sandbox read-only` for inspection or `--sandbox workspace-write` for project changes. Normal shell approvals still apply. In the interactive terminal, review the exact proposed command before approving it. Headless Bash requires explicit shell authority through `--permission full` or `--permission off`.

A model can request a background command with a tool call such as

```json
{
  "command": "wc -l src/*.ts",
  "description": "Count TypeScript lines",
  "run_in_background": true,
  "timeout_ms": 30000
}
```

The receipt supplies a `task_id` for the owning session. The queue runs one command at a time. It accepts up to four unfinished commands and retains up to 32 records for the lifetime of the pool. A command gets 120 seconds by default and at most 300 seconds, bounded by the turn deadline. Queue and sandbox preparation time count against the deadline. A canceled or expired queued command immediately frees its slot and cannot start later. The worker merges stdout and stderr and stops the command after 1 MiB of captured output.

| Model tool | Behavior |
| --- | --- |
| `task_query` | List this session's commands. Optionally select one `task_id` or filter the list by `status`. |
| `task_output` with `task_id` | Read up to 64 KiB of UTF-8 output. The default `wait_ms` is zero. A positive wait ends on new output, termination or timeout. |
| `task_output` with `task_ids` | Deduplicate up to 32 IDs. Wait for all tasks to finish or for `wait_ms`, default 30000. Results contain status and byte counts only. Missing and inaccessible tasks appear as `not_found`. |
| `task_stop` | Cancel a queued task or request termination of a running command. An optional `reason` is accepted. |

All output waits are capped at 30000 ms and the remaining turn time. A wait timeout leaves the command running. Omitting `offset` advances the session's independent cursor for that task. An explicit byte offset, including zero, leaves that cursor untouched. Use `next_offset` for the following page. A starting offset inside a UTF-8 character skips to its next boundary.

Terminal users can inspect commands with `/jobs` or `/jobs <id>`, replay output with `/output <id> [byte offset]` and request cancellation with `/stop <id>`. Session switches, permission or plan changes, interruptions and closing the terminal cancel pending work. Headless runs cancel and join outstanding work before leaving the turn. Collect required output before returning a final answer. The queue and its output are held in memory. Resuming a saved conversation does not restore processes or job handles.

## Verification

Run the following checks after building the CLI. The Python tests use a loopback model server. The background suite probes kernel and Bubblewrap support before exercising the shell.

```sh
blood test --guard -k delegation
blood test --guard -k jobs
python3 -B tests/test_delegation.py --bin ./mcode
python3 -B tests/test_jobs.py --bin ./mcode
```
