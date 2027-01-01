# Bunny in the local terminal

Run `./mcode --bunny` from a workspace with a configured model. The interactive coordinator can organize task spaces, remember recent agreements and run a foreground child task. The terminal also recognizes `MCODE_TUI_DEFAULT_AGENT=bunny`. A typical session might look like this.

```text
Create a task space called Release and set its goal to "Ship the desktop build".
/space
/space Release
Remember that Atlas Weekly is the new name for the Atlas board in this space.
/new-bunny Summarize the release goal and recent corrections.
/space clear
```

The sentences go to your configured model. The slash commands run locally. `/space` lists active spaces and marks the current selection. `/space <ID or name>` looks for an exact ID first, then an exact name. A miss leaves the selection unchanged and creates nothing. `clear` is reserved regardless of case, so use the ID to select a space named Clear. `/new-bunny [prompt]` resets chat history in the same Bunny session and keeps the selected space, ledger and task records.

## Spaces and revisions

The following operations use the `bunny_task_space_` prefix. A successful call returns a JSON object with `ok`, `command` and `response`. A failed operation has an `error` object with a code and message.

| Operation | Behavior |
| --- | --- |
| `list`, `get` | List active spaces or fetch one by `space_id`, including its context and recent activity. |
| `create`, `update` | Set a distinct active `name`, optional `goal` and `projects`. Updates retain omitted values. Project labels never grant access to files. |
| `delete` | Archive by ID when the user explicitly requests it. Any pending assignment in that space blocks archival. Archived spaces disappear from selection and turn context. The database retains their rows and history. |
| `ledger_read` | Read activity in reverse sequence. Pass `nextCursor` back as `cursor` for the same space. The default page holds 20 events and `limit` accepts 1 through 100. |
| `context_read` | Return the goal, Markdown summary and current `revision`. |
| `context_write` | Supply the ID, revision and either a complete `summary` or a nonempty `sections` array. A successful `end_turn: true` stops the turn without another model request. |

Read the current revision before every context edit. It is the first 12 lowercase hex digits of SHA-256 over the stored UTF-8 summary. On `SPACE_CONTEXT_CONFLICT` the write has no effect. Read again, merge the changes and submit the new revision. Unchanged text returns `changed: false`. Each section edit specifies a full heading line and its new content. Replacement covers subordinate headings, skips heading-like text inside code blocks and stops at a heading of equal or higher level. A heading accepts Unicode whitespace after its hashes, including U+3000. A tab after up to three spaces marks indented code. Empty content removes a section. New summaries start with English headings and edits recognize the corresponding Chinese headings.

Names are limited to 80 UTF-16 code units, goals to 10,000 and summaries to 32,000. A space can have at most 64 project labels occupying at most 32 KiB of encoded JSON. Space and working-state lists return at most 128 items, with a 128 KiB item budget and a `truncated` flag when needed. A known exact ID or name still resolves outside the displayed list.

## Working state

`working_state` maintains a ledger across conversations in the same workspace. Each mutation returns the affected entry. A list returns `revision` and `entries`. For example, a correction could use these arguments.

```json
{
  "action": "add",
  "kind": "correction",
  "text": "Use Atlas Weekly",
  "replaces": "Atlas board",
  "scope": "global"
}
```

- `add` accepts a `correction`, `constraint`, `open_question` or `context_gap` and up to 4,000 UTF-16 code units of text. Use `replaces` for the rejected practice in a correction. Scope defaults to `global` within the workspace. `space:<ID>` requires an active space.
- `update` takes an active `entry_id` and complete new `text`. It returns a new ID with `supersedes` and marks the old entry superseded in the same transaction. Omitted scope, rejected text and expiry are preserved.
- `close` takes an active `entry_id` and a reason. Both `answered` and `withdrawn` require a note. For `done` the note is optional.
- `list` can filter by kind, scope and status (`active`, `superseded` or `done`). An unfiltered list includes entries from other spaces in this workspace. Space selection controls the automatic prompt. All local spaces in the workspace remain accessible by ID.

Optional `expires_at` takes a future RFC 3339 timestamp with timezone. An empty value clears expiry. Reads show an expired entry as done immediately. The next successful working-state mutation records expiry events. The revision is the sequence of the latest committed ledger event.

Each eligible turn loads a fresh, bounded JSON snapshot containing the selected space and entries from its scope and the workspace. Active corrections and constraints take priority. Questions, gaps and closures appear for seven days after their latest change. Superseded entries and archived spaces are omitted. Use `list` or `context_read` to retrieve unabridged text. Changing selection does not remove existing chat messages.

## Foreground assignments

`assignment_create` uses the runtime's normal child task runner and permission checks. Supply an active space ID in `space`, plus `title`, `content`, `user_words` and a nonempty list of plain-text `done_when` criteria. The local roles are `worker`, `explore` and `verifier`. The project must be the current workspace. The child receives the assignment and a bounded snapshot for its target space. Children cannot call the coordinator tools.

Provide a stable `request_id` for repeatable dispatch. The first call reserves the request before the child starts and releases the database lock while it runs. The same request returns a stored result with `reused: true`, or `ASSIGNMENT_PENDING` while the outcome remains unconfirmed. Reusing the ID with different instructions fails. Without a supplied ID each call is independent. If interrupted after reservation, inspect the work before submitting another request. There is no automatic replay.

Archival and assignment settlement use separate, serialized write transactions. If an assignment is pending, archiving its space returns `ASSIGNMENT_PENDING` without changing the space or closing questions. Other spaces can still be archived. Once the assignment settles, archiving succeeds and an identical retry can still retrieve its receipt. A new assignment requires an active space. An interrupted reservation can block archival indefinitely because the local port has no automatic expiry or recovery command.

Settlement rechecks the space before recording any results. If an older client has already archived it, the tool returns `ASSIGNMENT_RECORD_ERROR`. The reservation stays pending, no task events are added and all questions retain their prior status.

A confirmed child session produces `task.dispatched` and either `task.completed` or `task.failed` in the space ledger. The receipt includes its session ID and a bounded report. A rejection before a child session exists produces no dispatch event. On success, `closes_question_ids` can close active open questions in the target space or workspace. Completion reflects the runner's returned status. The coordinator does not independently verify every claim in the report.

## Storage and boundaries

The port stores plaintext SQLite data at `<dataDir>/miniblood/bunny/<SHA-256 of normalized absolute cwd>/bunny.sqlite`. Use a trusted, private data directory. On POSIX the Bunny directories are created with mode `0700` and the database with `0600`. The store rejects symbolic links along the directory path, linked or nonregular database files, unexpected workspace identity and oversized stores. Each workspace has a 64 MiB database limit. Reads of absent workspaces use temporary in-memory state. Mutations use bound SQL parameters and `BEGIN IMMEDIATE`. Lock acquisition retries for a bounded period, with no automatic replay of a failed commit.

The port does not open or migrate upstream Bunny databases. The configured model can receive stored agreements and space summaries on later turns. Keep secrets out of these records. Archiving and chat reset preserve local records.

This subset omits upstream background maintenance, automatic content review and source-message attribution, space merge/split and session rebinding, remote or queued assignments, worktrees, attachments, task follow-ups and the artifact library. No `/library` command is advertised. Space summaries live in SQLite and the coordinator does not write to a project `context.md`.

## Checking parity

The reference is [MiniMax Code at 17405ed](https://github.com/MiniMax-AI/minimax-code/tree/17405ed74dc78f592f16e0e486ec6330f31879fc). Cases follow the [space tool specs](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/agent-tools/src/desktop/local-bunny-space-tools.ts), [working-state contract](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/local-runtime-v2/src/service/working-state/working-state.tool.ts), [assignment tools](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/agent-tools/src/desktop/local-assignment-tools.ts) and [space selection tests](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/tui/test/unit/tui-bunny-space.test.ts).

With Blood 0.0.22 and the package dependencies available, run the focused checks from the project root.

```sh
blood test --engine native src/bunny/bunny*.blood
blood build --dev -o mcode
MCODE_BIN="$PWD/mcode" python3 -B tests/test_bunny.py -v
```

The native tests exercise transactional state transitions, a controllable expiry clock, invalid input, storage failures, section edits and assignment retries. The Python suite runs the built CLI on a POSIX pseudoterminal under temporary profiles and uses a loopback model. It checks actual tool advertisements, permission denial, child requests, state after restart, stale writes, lock contention, private file checks and SQLite integrity. These are local contract checks against the pinned source. They do not execute the upstream model service or establish complete product parity.
