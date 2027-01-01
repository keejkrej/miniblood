# What the parity suite covers

The [66 CLI scenarios](parity.md) make 74 CLI invocations per executable. Of those, 64 run `exec` (including help, invalid inputs and review), eight run `provider`, one prints root help and one prints the version. **No scenario opens the terminal UI or starts ACP.** Of the 17 tools advertised in the official `exec.json` capture, six return a tool result to the scripted model.

The native binary can use a [Token Plan through an external OAuth helper](../README.md). Built-in sign-in, remote MCP authorization, marketplace installs, live steering and queued agent follow-ups remain gaps. For automation, check permission gates, session portability and the [PTC subset](ptc.md) before relying on an upstream workflow. The [SDK workflows](../tests/workflows/README.md), [Desktop bridge tests](bridge.md), [plugin checks](plugins.md) and the [PTC comparison](../tests/ptc_parity/README.md) are separate from the 66 scenarios.

This inventory records implementation scope. **Supported** means the stated operation has a test. **Limited** means a subset works, with the boundary stated in the row. **Missing** means the upstream operation is unavailable, even if the spelling is recognized. Evidence names point to [scenarios](../parity/cases.py), [Python tests](../tests) or Blood files by basename. A source reference identifies where to inspect a decision or omission. Only running the relevant checks can establish a result for a build.

## Command families

The [published 0.9.4 capture](../parity/golden.json) advertises `app`, `app-server` and `ppt`. The [pinned source](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/tui/src/cli/program.ts) registers `telemetry` instead. The table takes the union. `help.root` compares names without dispatching those commands. Running `mcode` without a subcommand opens the [terminal](#terminal-slash-commands).

| Root | Status | Evidence | Scope in Blood |
| --- | --- | --- | --- |
| `exec` | limited | `exec.stream` `session.resume` `schema.mismatch` `review.finding` | Text, JSON, streams, local resume, schema checks and Git review. No upstream store compatibility guarantee or full JSON Schema vocabulary. |
| `provider` | limited | `provider.save` `provider.activate` `provider.rejected` `test_providers.py::test_round_trip_protocols` | API keys and custom providers. The differential runs use Chat Completions only. |
| `init` | limited | `cli.blood` `ui.blood` | Prompts the model to create AGENTS.md if absent. No bundled upstream init skill. |
| `acp` | limited | `test_acp.py::test_model_mode_prompt_and_history` `test_acp.py::test_approval_is_once_and_bound_to_one_tool_call` | Stdio, read-only by default, host approval for edits with `ask`. No ACP login, shell or MCP execution. |
| `mcp` | limited | `test_mcp.py::test_passive_commands_and_named_test` | List, inspect and test local stdio servers. Project preview only. No OAuth login, logout, approval or revocation commands. |
| `plugin` | limited | `test_plugins.py::test_toggle_local` | List and toggle local skill packages. No marketplace management, install or removal. |
| `app-server` | limited | `test_bridge.py::test_workspace_metadata_paging_and_read_only_projection` | Read-only foreground stdio service. No daemon or SSH proxy. |
| `ppt` | limited | `test_bridge.py::test_ppt_envelope_input_modes_and_task_error` | Preview protocol requires a local Desktop task connection. No rendering host. |
| `app` | missing | `test_bridge.py::test_linux_desktop` `bridge.blood` | Linux reports an unsupported platform. Desktop launch is unimplemented. |
| `login` `logout` `update` `telemetry` | missing | `cli_args.blood` | No managed account flow, self-update or telemetry inspection. |

`session import <path-to-messages.jsonl> [--json]` is a Blood extension outside these upstream families. It copies one trusted v2 conversation into a new native session. The `session.resume` scenario reopens history created by each CLI itself and says nothing about cross-store migration.

## Terminal slash commands

The [TUI catalog](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/tui/src/tui/commands/catalog.ts) includes aliases and search-only commands. Availability upstream can depend on session, idle, side, account and advisor state. Blood restricts workspace actions in lightweight mode and mutations in side conversations. Skill names vary with discovery. `/init` is a skill upstream and a built-in prompt here. ACP has a separate command menu.

| Slash | Status | Evidence | Scope in Blood |
| --- | --- | --- | --- |
| `/help` `/quit` `/exit` | supported | `test_terminal.py::test_pipes_are_plain_and_never_treated_as_local_shell_input` `ui.blood` | Show local commands or end the session. |
| `/new` `/clear` | supported | `test_terminal.py::test_launch_model_applies_only_to_the_startup_session` `ui.blood` | Start fresh outside Bunny. |
| `/sessions` `/resume` `/rename` `/fork` `/parent` | limited | `test_terminal.py::test_turn_history_fork_rewind_side_and_export` | Local session list, switch, rename, branch and return. Use an ID or list number to resume. |
| `/history` `/transcript` `/rewind` `/edit` | limited | `ui.blood` `ui_display.blood` | List prompts, filter messages, drop recent turns or replace the last prompt. Files stay unchanged. |
| `/side` `/btw` | limited | `test_terminal.py::test_side_toggle_preserves_independent_drafts_and_history` | Temporary read-only branch. No concurrent question during a running turn. |
| `/retry` | limited | `test_terminal.py::test_compacted_failure_saves_tool_results_and_retry_does_not_repeat` | Retry the last failure or continue from recorded tool results. |
| `/goal` | limited | `test_terminal.py::test_goals_never_restart_without_consent` | Up to three turns per start or resume, token threshold checked between turns. |
| `/plan` `/permission` | limited | `test_terminal.py::test_paste_is_data_and_shell_requires_direct_authorization` | Read-only planning and local policies. `auto` selects `smart` without upstream cloud classification. |
| `/review` | limited | `ui.blood` `cli_review.blood` | Uses local Git review. The headless review cases do not exercise this command. |
| `/tasks` | limited | `ui_display.blood` | Shows session todos. Use `/jobs` for local background Bash. No background agent panel. |
| `/status` `/model` `/provider` `/advisor` | limited | `ui.blood` `ui_display.blood` | Inspect configuration, select explicit models or disable the advisor. No account editor or global advisor switch. |
| `/context` `/compact` `/usage` | limited | `ui_display.blood` `ui_sessions.blood` | Local estimates, history condensation and reported token counts. No custom compaction instructions. |
| `/skills` `/plugins` `/mcp` `/reload` | limited | `test_terminal.py::test_offline_actions_and_explicit_clipboard_transfer` `ui.blood` | Inspect local capabilities and refresh skills. No online catalog or authorization UI. |
| `/copy` `/export` | limited | `test_terminal.py` `ui_sessions.blood` | Explicit OSC 52 transfer in a compatible terminal or a new Markdown file. |
| `/theme` `/hotkeys` | limited | `ui_actions.blood` | Session color toggle and shortcut help. No key rebinding. |
| `/doctor` | limited | `test_terminal.py::test_doctor_checks_local_configuration_without_a_request` `test_terminal.py::test_doctor_rechecks_missing_malformed_and_unsafe_profiles` | Check local configuration from the main or side chat. No live provider probe. |
| `/add-dir` | missing | `ui.blood` | No extra completion roots. |
| `/steer` `/queue` | missing | `ui.blood` | No live steering or follow-up queue controls. |
| `/login` `/logout` `/checkin` `/feedback` `/update` `/changelog` | missing | `ui.blood` | No account, reporting or release UI. |
| `/settings` `/suggestions` `/statusline` | missing | `ui.blood` | No preference panels or next-message suggestions. |

Upstream reserves these internal controls outside normal slash discovery. Some lack public handlers. A matching token can perform a different operation in Blood.

| Internal | Status | Evidence | Scope in Blood |
| --- | --- | --- | --- |
| `/archive` | missing | `ui.blood` | No session archiving. |
| `/config` | limited | `test_terminal.py::test_doctor_checks_local_configuration_without_a_request` `test_terminal.py::test_config_uses_explicit_path_and_filters_terminal_controls` | Blood includes this upstream internal command in help and completion. Show effective settings in the main chat without credentials or endpoint URLs. |
| `/decision` `/allow` `/always` `/deny` `/permissions` | missing | `ui.blood` | Manage pending decisions. Blood uses approval prompts and aliases `/permissions` to mode selection. |
| `/stop` | missing | `ui_jobs.blood` | Interrupt the current turn. Blood uses Ctrl+C for this and `/stop ID` for a sandboxed job. |

| Bunny | Status | Evidence | Requires interactive `--bunny` |
| --- | --- | --- | --- |
| `/space` `/new-bunny` | limited | `test_terminal.py::test_bunny_tool_space_selection_survives_reset_and_restart` | Select a local space or reset chat while keeping the ledger. |
| `/library` | missing | `ui_bunny.blood` | No deliverable browser. |

## Model tools

A **round trip** requires the official CLI to offer the tool and send the scripted model a matching call and result in the next request. The checker verifies each cited scenario by tool name and call ID. This includes only the scripted inputs. `tool.lightweight` also checks an unoffered write and `tool.limit` has a [reviewed difference](../parity/differences.json). Blood omits tools in lightweight mode. Plan and review restrict access to inspection.

| Round trip | Status | Evidence | Scope in Blood |
| --- | --- | --- | --- |
| `read` | limited | `tool.read` `tool.stream` | Bounded UTF-8 workspace reads. No native PDF or media decoding by this tool. |
| `write` `edit` | limited | `tool.write` `tool.edit` `tool_tests.blood` | Workspace writes and exact replacements under the active edit policy. Existing-file overwrites require a fresh read. |
| `glob` `grep` | limited | `tool.glob` `tool.grep` `tool_tests.blood` | Bounded local searches with Blood pattern and ignore rules. |
| `bash` | limited | `tool.bash` `test_sandbox.py` | The comparison runs a foreground printf. Headless Bash requires full or off. Background Bash also needs [Linux isolation](sandbox.md). |

The next names appear in the official `exec.json` catalog without an invocation in the 66 cases. Blood can expose a different catalog under the same options. The evidence below comes from outside those scenarios.

| Catalog only | Status | Evidence | Scope in Blood |
| --- | --- | --- | --- |
| `todowrite` | supported | `tool_tests.blood` | Replace the local session todo list and reject invalid entries. |
| `skill` | limited | `test_skills.py::test_only_the_selected_body_reaches_the_model` | Load a discovered [local skill](skills.md). No full bundled upstream skill set. |
| `task` | limited | `test_delegation.py::test_worker_actual_writes` `test_delegation.py::test_task_rejections` | Bounded foreground child. No nested or asynchronous delegation. |
| `task_append` | limited | `test_delegation.py::test_append_preserves_child_context` | Follow up synchronously with a successful child in the same parent turn. [Delegation limits](tasks.md) still apply. |
| `task_query` `task_output` `task_stop` | limited | `test_jobs.py` | Local sandboxed Bash jobs only. Tests can skip without Bubblewrap. |
| `tool_search` `mcp_invoke` | limited | `test_mcp.py::test_exec_defers_large_catalog_searches_and_invokes_the_original_target` | Deferred [stdio MCP](mcp.md) catalogs require trusted servers, full or off and no sandbox. |
| `web_fetch` `web_search` | limited | `test_web.py` | [Explicit origins or search endpoint](web.md), full or off and no sandbox. No managed search service. |

The [agent configuration](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/config/src/agent-capabilities.ts) adds the following selectable native IDs beyond that catalog and the Matrix MCP IDs. Registration alone does not grant service access.

| Native | Status | Evidence | Scope in Blood |
| --- | --- | --- | --- |
| `advisor` | limited | `test_delegation.py::test_advisor_binding_isolated` | Explicit model, bounded transcript and one tool-free request per consultation. [Delegation restrictions](tasks.md) apply. |
| `save_run_code_script` | missing | `ptc_children.blood` | No saved PTC scripts. |
| `website_deploy` | missing | `runtime_tools.blood` | No managed publishing. |

The [managed tools worker](../support/managed/README.md) runs the pinned upstream implementations. The [worker suite](../support/managed/test.cjs) exercises every tool with simulated transfers and API responses. The native CLI tests cover registration, dispatch and permission gates.

| Matrix | Status | Evidence | Scope with the worker |
| --- | --- | --- | --- |
| `images_understand` `image_synthesize` `images_search_and_download` `image_reverse_search` | limited | `runtime_managed.blood` `test_managed.py` | Image analysis, generation and search with workspace files. |
| `submit_video_generation` `query_video_generation` `gen_videos` `batch_text_to_video` `batch_image_to_video` `videos_understand` | limited | `runtime_managed.blood` `test_managed.py` | Submit and query jobs, batch generation and video analysis. |
| `get_voice_list` `batch_text_to_audio` `batch_text_to_music` `synthesize_speech` `batch_synthesize_speech` `audios_understand` `transcribe_audio` | limited | `runtime_managed.blood` `test_managed.py` | Voices, audio generation, analysis and transcription. |

The [namespace registry](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/agent-tools/src/shared/builtin-tool-namespaces.ts) groups tools by host capability. These rows describe model-facing families, including Desktop-only groups. Actual availability depends on the host, agent, enabled features and skills.

| Namespace | Status | Evidence | Scope in Blood |
| --- | --- | --- | --- |
| `bunny.task` | limited | `test_bunny.py::test_selected_space_ledger_reset_restart_and_archive` | Local space operations, context and ledger. No merge, split, task model selection or session linking. |
| `session.manage` `session.dispatch` `agent` `mcp` | missing | `runtime_tools.blood` | No namespaced management or dispatch tools. CLI and ACP commands are separate. |
| `sidebar.section` `sidebar.project` `sidebar.view` `panel` `app` | missing | `runtime_tools.blood` | No Desktop navigation, app or panel tools. |
| `cron` `memory` `website` | missing | `runtime_tools.blood` | No managed schedules, memory tools or site administration. |

Additional examples outside the extracted registries depend on the host or turn.

- [PTC](ptc.md) is limited to opt-in `run_code` with an installed worker and [four read-only child tools](../tests/test_ptc.py).
- [Bunny](bunny.md) has [local `working_state` and foreground `assignment_create`](../tests/test_bunny.py), without remote assignments or continuations.
- Blood uses response markers for `/goal`. The [goal tools](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/agent-modules/goal/src/tool-defs.ts) `get_goal` and `update_goal` are missing.
- The [upstream browser](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/agent-tools/src/desktop/builtin-browser-defs.ts) and its `run_script` action are missing. [Web fetch](web.md) reads HTTP responses without a browser.
- The worker provides all 12 [Desktop Space tools](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/agent-tools/src/space/tool-names.ts) for cloud Drive access and [signed object storage transfers](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/agent-tools/src/cloud/matrix-tools/file-transfer.ts) for media. Bunny task spaces remain local.

## Verify the inventory

Run from the repository root with Python 3.10+. The inventory and its regression tests work offline. The last two commands also require Git and a pinned checkout with no tracked changes.

```sh
umask 077
python3 -B tests/coverage/check.py
python3 -B -m unittest discover -s tests/coverage -v
python3 -B tests/coverage/check.py --upstream /path/to/minimax-code
python3 -B tests/coverage/check.py --upstream /path/to/minimax-code --extract
```

The [checker](../tests/coverage/check.py) validates the approved CLI snapshot, partitions the captured tools by observed results and checks each table against its name set. It rejects duplicate or omitted names, unknown statuses, broken local file links, stale evidence and round-trip rows without a matching tool case. `--upstream` re-extracts command registrations, TUI descriptors, aliases, Bunny contributions, tool IDs and namespace keys and compares them with the [source fixture](../tests/coverage/upstream.json). `--extract` prints just that fixture for review. On a reference change, inspect the declarations and gates before replacing it and updating the tables. The checker never runs a CLI, exercises a service or judges the accuracy of the status text.
