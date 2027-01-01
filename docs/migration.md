# Continue a MiniMax Code conversation in Blood

`mcode session import` is a one-way native extension. It copies one completed conversation from a MiniMax Code v2 `messages.jsonl` file into a fresh Blood session. Each import gets a new ID. The original CLI keeps its own history.

**Only import a transcript you trust.** The source workspace is unverified. Review the conversation, including tool arguments, results and images, for sensitive material. Import runs locally without executing historical calls or contacting a model. Resuming the new session sends its history to the selected provider under the usual context and compaction rules.

## Import and resume

Finish the source turn and close its writer. Select a single file under the original data directory, usually `~/.minimax/v2/sessions/YYYY/MM/DD/<session-directory>/messages.jsonl`. A regular copy in another location also works. Run these commands from the repository root with a built `./mcode`.

```sh
workspace=/absolute/path/to/project
history=/absolute/path/to/messages.jsonl
./mcode --cwd "$workspace" --profile work session import "$history" --json
```

The JSON receipt contains `sessionId`, `cwd`, `title`, `messageCount` and `warning`. Omit `--json` for text. Use the returned ID with the same workspace and profile. Configure that profile's provider separately before sending another prompt.

```sh
session_id='paste-the-returned-sessionId-here'
./mcode --cwd "$workspace" --profile work --session "$session_id"
./mcode --cwd "$workspace" --profile work exec --session "$session_id" "Summarize what remains."
```

The first command opens the interactive session. The second runs a single prompt. An import also becomes eligible for `--continue`, which selects the latest active native session in that workspace and profile. An explicit ID avoids ambiguity if another session changes.

Relative source paths start at the selected `--cwd`, which defaults to the current directory. The destination uses normal native profile selection, including any data directory override. Blood stores the snapshot under `miniblood/sessions` within that profile. It never searches for upstream sessions at startup. Import reads only the selected source file. It leaves SQLite, manifests, attachment paths and previous snapshots alone.

## Accepted history

The importer targets the [v2 envelope](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/local-runtime-v2/src/infra/file/canonical-history-jsonl.ts) and [user text provenance](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/harness/src/compaction/algorithm/genuine-user-query.ts) in the source revision used for MiniMax Code 0.9.4 comparisons. It accepts a conservative subset.

- Each UTF-8 JSON line must have a unique `message_id` (digits or a `msg-` prefix), a `turn_id` and a timestamped `message`. Optional `turn_config` on a user row and `history_artifact` on the first row are checked structurally and discarded. There is no verification of source identity or snapshot lineage.
- A turn starts with one user message and ends with a visible assistant reply. If present, `genuineUserQueryText` must be a nonempty string and takes precedence over any range. When that field is absent, `canonicalTextRange` selects the exact UTF-16 slice of a string or the single text block. Host reminders outside that range are excluded. The first genuine prompt supplies the native title using the ordinary first-line and length limits.
- A user message can include up to 20 inline PNG, JPEG, GIF or WebP images totaling 5 MiB decoded. Import checks canonical base64, media type and container signatures, without rendering the image or validating decoded pixels. It retains the bytes as data URLs. Text attachments embedded in host reminders are excluded.
- Assistant text and `toolCall` blocks become native history. Each call needs a unique ID, a name and a JSON argument object. All matching `toolResult` rows must immediately follow the group, in any order, with the same turn ID and tool names. Text, call IDs and error flags are retained. The next assistant response can open another group. Tool results must contain only text blocks. An image in a tool result stops the import because the native session cannot replay it without adding a synthetic user turn.
- Import discards reasoning, provider signatures, usage, tool details, system prompts, model configuration, approvals, plans and goals. It rejects system or custom roles, compaction boundaries, host-only and ambiguous queries, unsupported media and tool result blocks, overlapping turns and incomplete histories. It does not repair or silently skip rows.

The source must be a regular file with no symlink components. Limits are 32 MiB per file, 8 MiB per line, 10,000 rows, 32 JSON nesting levels and 65,536 values per row. Identifiers and tool names are limited to 512 bytes without whitespace. Duplicate keys, nonfinite numbers and invalid Unicode are rejected. Validation finishes before any native session is published. Usage errors exit 2. Source, validation or save errors exit 1 with a diagnostic on stderr. If a durable save reports a sync failure after publishing, check the reported ID before retrying.

## Verify the handoff

The [integration tests](../tests/test_migration.py) use disposable profiles and the [loopback provider](../tests/workflows/model.py). The regular run uses a sanitized transcript and needs no Node installation, external credentials or network service.

```sh
python3 -B tests/test_migration.py -v
```

For a fresh capture, use the [pinned published installation](parity.md#reproduce-the-upstream-run) and the [pinned source checkout](../tests/workflows/README.md). The optional test verifies the CLI bundle and upstream network guard, then runs the published CLI with an inline PNG and a scripted `read` of a temporary file. It continues the same official session with a second Unicode prompt and imports the actual JSONL into another workspace and profile.

```sh
MCODE_OFFICIAL_BIN="$ref" MCODE_UPSTREAM=/path/to/minimax-code \
  python3 -B tests/test_migration.py -v Migration.test_published_cli
```

Both versions of the handoff test check the exact six native messages, a fresh ID, the visible title, source integrity, zero provider connections during import, isolation from other workspaces and profiles, and the next Chat Completions request. This is a separate interoperability check for the Blood extension. It does not add a matching command to the [differential CLI suite](parity.md).
