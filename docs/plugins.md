# Local plugins

A local plugin groups Markdown [skills](skills.md) under a name. Blood reads packages placed directly under the selected profile's `plugins` directory. For example, `~/.minimax/plugins/reports` can supply `/reports:outline`. A named profile such as `--profile work` normally uses `~/.minimax-work/plugins`. An explicit `MINIMAX_DATA_DIR` or `MAVIS_DATA_DIR` uses that directory as the profile root.

## Inspect and switch packages

```sh
mcode plugin list
mcode plugin list -m local --available --json
mcode plugin disable reports@local
mcode plugin enable reports --json
```

Use `/plugins` to inspect the local list in an interactive session. `[*]` means enabled and `[-]` means disabled. Selectors compare ASCII names without regard to case. The `@local` suffix is optional. The selector comes from the manifest, even when the folder has a different name.

The local catalog contains installed packages only. `--marketplace local` and `-m local` select this catalog. `--available` is accepted and the JSON `available` array remains empty. JSON switches return one package. The list and switch commands report validated skill counts, including for disabled packages. A package that contributes no usable skills reports zero. The app and MCP counts are always zero because the reader only contributes skills. A failed operation writes a diagnostic to standard error and exits unsuccessfully.

## Create a local skill package

In the default profile, create these two files using a private umask such as `077`. Choose a new directory so existing packages are left intact.

`~/.minimax/plugins/reports/.minimax-plugin/plugin.json`

```json
{
  "schemaVersion": 1,
  "name": "reports",
  "description": "Review notes and prepare an outline.",
  "skills": ["skills/outline/SKILL.md"]
}
```

`~/.minimax/plugins/reports/skills/outline/SKILL.md`

```markdown
---
name: outline
description: Prepare an outline from notes.
---
Group the following notes by topic and call out open questions.

$ARGUMENTS
```

Run `mcode plugin list -m local` and look for `reports@local`. With a configured model, run `mcode exec '/reports:outline release notes'`. A model can also request `{"name":"reports:outline"}` through the `skill` tool. Names and descriptions can go to the provider before a skill is selected. The full selected file, including its frontmatter and location, can reach the provider and session history.

## Selection and trust

- On reaching the package or manifest budget, discovery and management keep the packages already validated in sorted order. A manifest that would exceed the remaining byte budget ends the scan. Enabled skills are counted first. If the skill budget runs out, a package stays listed and switchable, with only the skills validated during that scan included in its count.
- The supported [manifest layouts](skills.md#local-plugin-directories) are Agent Plugins 1.0.0, MiniMax, Claude-compatible and Codex-compatible. The reader validates skill-related fields and also accepts minimal manifests like the example. It does not validate a complete upstream installation package.
- Explicit `--plugin <directory>` selections take precedence in argument order. Automatic packages follow in sorted directory order. The first valid manifest for each case-insensitive name wins, even if disabled. Package directories starting with `.` or containing `@` are skipped during automatic discovery to avoid hidden and managed installations. An explicit directory outside the profile does not become an installed package.
- The active profile, its `plugins` directory and the automatic package paths used to load manifests and skills must belong to the effective user. They must have no group or world write bits. On systems with a group-writable default umask, create package directories with mode `0700` and files with mode `0600`. Symbolic links and multiply linked files are refused. Each directory is traversed without following symlinks. The [scan limits](skills.md#invocation-and-limits) also apply to plugin skills.
- A discovered package starts enabled. Disabling records its canonical directory in the profile's private `mcode-plugins.json`. The switch survives a manifest name change at the same path. It applies to explicit selections of that profile package too. A new directory starts with its own setting. Old disabled roots remain recorded if directories disappear.
- Switching takes a lock on `mcode-plugins.lock`, reads the latest state, writes and syncs a private temporary file, and atomically renames it inside the same anchored profile directory. Both state and lock files are created with mode `0600`. No command modifies package files or the upstream database. A concurrent writer gets an error and can retry. A malformed or unsafe state file blocks automatic plugins and updates until the profile owner repairs it. Independent explicit packages still work.
- The next discovery observes a change. Use `/reload` to refresh interactive skill completion. Lightweight turns and code review skip skill discovery. A disabled skill cannot retract content that was already sent or saved.

This port does not install, remove or update packages, contact marketplaces, follow linked installations, launch MCP servers, run plugin hooks or commands, host apps or agents, or manage grants. The Markdown is untrusted reference text and does not change tool permissions.

## Verify the behavior

Run the native suites with the loopback model from the repository root.

```sh
blood test src/skills/skill_tests.blood src/plugin/plugin_tests.blood
blood build -o mcode
python3 -B tests/test_skills.py -v
python3 -B tests/test_plugins.py -v
```

Four tests also run against published MiniMax Code 0.9.4. They compare the same fixtures, sorted text rows, installed and available JSON, counts, case-insensitive switches across processes and missing-selector errors. Follow the [parity setup](parity.md#reproduce-the-upstream-run) to prepare `ref`. On Linux with Bubblewrap, the following limits writes to an isolated temporary directory and disables external networking.

```sh
plugin_tmp=$(mktemp -d)
for binary in "$PWD/mcode" "$ref"; do
  TMPDIR="$plugin_tmp" MCODE_BIN="$binary" bwrap \
    --die-with-parent --unshare-net --unshare-pid --ro-bind / / \
    --dev /dev --proc /proc --bind "$plugin_tmp" "$plugin_tmp" --chdir "$PWD" \
    python3 -B tests/test_plugins.py -v \
      Plugins.test_list_local \
      Plugins.test_toggle_local \
      Plugins.test_compatible_display_metadata \
      Plugins.test_unknown_local_selector || exit 1
done
rmdir "$plugin_tmp"
```

The remaining tests exercise Blood's storage, profile isolation, malformed and linked state, lock contention, unsupported requests, local plugin selection, and what reaches the model. The observed upstream contracts come from the pinned [package scan](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/local-runtime-v2/src/service/plugin-system/plugin/package/package-readers.ts#L172), [disabled roots](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/local-runtime-v2/src/service/plugin-system/plugin/runtime/repository.ts#L222), [CLI](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/tui/src/cli/plugin-command.ts#L121) and [capability mapping](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/tui/src/runtime/adapters/plugin-access.ts#L203).
