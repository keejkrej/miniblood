# Local skills

A skill supplies Markdown reference material to an ordinary agent turn. To try one, create `.agents/skills/outline/SKILL.md` in a workspace.

```markdown
---
name: outline
description: Organize a set of notes into an outline.
---
Group the following notes by topic and keep open questions in a separate section.

$ARGUMENTS
```

Run `mcode exec '/outline notes about the next release'` with a configured model. In the interactive terminal, use `/skills` or `/skills outline` to inspect the catalog and `/reload` to refresh it. The skill tool accepts a JSON object such as `{"name":"outline"}`. Supply a catalog name without a slash. A tool call cannot select a file by path.

Discovery reads each candidate locally to validate it and extract metadata. A name defaults to the directory name. If the YAML description is missing, the first non-heading paragraph becomes the description. **Those names and descriptions can go to the configured provider.** Put private details outside skill files. Once selected, the full file, including its frontmatter, may be sent to the model and saved in session history. Tool results include the location as a `files:///` URI.

## Sources and precedence

Each standalone source contributes one level of `<folder>/SKILL.md` files. The first valid entry for a name wins, ignoring ASCII case. Within one directory the loader sorts folder names before resolving duplicates.

| Order | Location | Source key and default priority |
| --- | --- | --- |
| 1 | `<workspace>/.minimax/skills` | `workspace-minimax`, 65 |
| 2 | `<workspace>/.claude/skills` | `workspace-cc`, 60 |
| 3 | `<workspace>/.agents/skills` | `workspace-agents`, 55 |
| 4 | `<dataDir>/agents/mavis/skills` | Active profile, agent scope |
| 5 | `<dataDir>/skills` | Active profile, global scope |
| 6 | `~/.claude/skills` | `user-cc`, 40 |
| 7 | `~/.codex/skills` | `user-codex`, 35 |
| 8 | `~/.agents/skills` | `user-agents`, 30 |

The active data directory normally defaults to `~/.minimax`. A named profile such as `--profile work` selects `~/.minimax-work`. The same profile resolver handles `MINIMAX_DATA_DIR` and `MAVIS_DATA_DIR` for skills and configuration. Relative data directories resolve from the directory where you launched the CLI, even when `--cwd` selects a different workspace.

Set these options in the selected configuration file. This example raises the priority of workspace Agent Skills and disables the user Codex directory.

```yaml
skills:
  external:
    enabled: true
    walkUp: false
    sources:
      workspace-agents:
        priority: 90
      user-codex:
        enabled: false
```

- `enabled: false` under `external` disables workspace and home compatibility sources. Profile skills, [local profile plugins](plugins.md) and explicitly selected plugins remain available. A configuration read error also disables external scanning.
- Priorities only compete within the workspace or home group. A user priority cannot displace a profile entry. The legacy keys `workspace-claude` and `user-claude` are aliases for the corresponding `-cc` keys.
- Parent discovery requires `walkUp: true` in Blood. It stops at the nearest `.git` directory or worktree marker file. If no marker is found within 64 directories, only the selected workspace contributes. At the same source priority, nearer directories win. Upstream enables the walk by default.
- The active catalog excludes native slash commands and protected system skill names. Workspace entries also cannot claim MiniMax's reserved built-in skill names. This port does not install MiniMax's bundled skills. Lightweight conversations and code review skip discovery.

## Local plugin directories

The active profile also contributes local skill packages under `<dataDir>/plugins/*`. Use `mcode plugin list -m local` or `/plugins` to inspect these packages. See [Local plugins](plugins.md) for trust requirements, disabling and re-enabling a package, and verification.

`--plugin <directory>` is a repeatable Blood option for explicitly selected local skills. For a minimal MiniMax example, put the following JSON in `./reports/.minimax-plugin/plugin.json` and the sample Markdown above in `./reports/skills/outline/SKILL.md`.

```json
{
  "schemaVersion": 1,
  "name": "reports",
  "skills": ["skills/outline/SKILL.md"]
}
```

```sh
mcode exec --plugin ./reports '/reports:outline release notes'
```

A plugin contributes `plugin:skill` names. Failures are local to discovery. The reader ignores unsupported entries and contributes no skills from an invalid path list. It accepts these skill-related fields and layouts.

| Manifest in the selected directory | Skill selection |
| --- | --- |
| `plugin.json` | Agent Plugins 1.0.0, with `$schema` set to `https://agent-plugins.org/schemas/1.0.0/plugin.schema.json`. Up to 64 direct child directories of `skills/`. Lowercase alphanumeric and hyphenated skill names must match their directories. |
| `.minimax-plugin/plugin.json` | Explicit `skills/<name>/SKILL.md` references relative to the package root. If present, `schemaVersion` must be 1. Frontmatter names must match the directory. |
| `.claude-plugin/plugin.json` or `.codex-plugin/plugin.json` | The default `skills/` directory plus the directories in `skills`, a string or list. A directory can contain its own `SKILL.md` or direct child skill directories. |

Plugin skills require a nonempty frontmatter description. Only simple, package-relative manifest paths are accepted. Absolute references, parent segments, backslashes, globbing and duplicate MiniMax references are refused. This reader does no package installation, marketplace access, signature verification, full package validation, hook dispatch, MCP startup or command execution. In the pinned upstream CLI, `--plugin` selects an installed plugin for MCP login or logout.

## Invocation and limits

- Standalone names and each side of `plugin:skill` begin with an ASCII letter or digit and continue with ASCII letters, digits, dot, underscore or hyphen. The whole command name is limited to 128 bytes.
- Direct invocation preserves the prompt and appends the chosen Markdown in an escaped `<preloaded-skill>` reference block. `$ARGUMENTS` is replaced once per occurrence with the trimmed text after the command name. The `skill` tool leaves that placeholder literal. Both paths expand `{{DATA_DIR}}` to the active profile directory. Substitutions never evaluate shell or template expressions. An unavailable or unrecognized invocation leaves the prompt unchanged.
- The CLI resolves the explicitly chosen workspace and plugin directories before discovery. Below those roots, skill directories and files must resolve to their own paths. The same check applies to user sources. This intentionally skips linked skill installations that some upstream compatibility roots allow. Final file opens use nonblocking, no-follow mode. The loader rejects nonregular or multiply linked files and rechecks file identity, length and timestamps. On Linux it also checks the opened path through `/proc/self/fd`. A changed entry must be rediscovered.
- Files must be UTF-8 without NUL, ESC or a byte-order mark. The skill file and substituted Markdown each have a 1 MiB limit. YAML frontmatter and plugin manifests each have a 256 KiB limit. Invalid YAML or a missing closing delimiter rejects the entry. Descriptions are single-line and capped at 1,024 UTF-8 bytes. The tool schema budgets 20,000 bytes for descriptions and retains names when descriptions no longer fit.
- A scan accepts up to 512 skills and attempts up to 1,024 skill candidates. The 64 MiB read budget includes rejected, invalid and changed skill files. Each native directory scan stops at the first entry over 1,024 and skips the oversized directory before sorting. The whole scan allows 8,192 directory entries, including unrelated files. Local plugin discovery also limits candidates to 256 packages and attempted manifest reads to 8 MiB.
- Skill text conveys no permissions. The same tool policy applies before and after a load. An ordinary model can still act on the provided text using its enabled tools, so review skills from unfamiliar workspaces.

## Verify the behavior

Run the native tests and CLI checks from the repository root. The CLI suite uses a disposable home, synthetic provider credentials and the shared loopback model. `MCODE_BIN` can select a different binary.

```sh
blood test src/skills/skill_tests.blood
blood build -o mcode
python3 -B tests/test_skills.py -v
```

Four cases also run directly against the published MiniMax Code 0.9.4 CLI. Follow the [parity setup](parity.md#reproduce-the-upstream-run) to prepare `ref`. On Linux with Bubblewrap, the following runs both binaries with only a private scratch directory writable and no external network.

```sh
skill_tmp=$(mktemp -d)
for binary in "$PWD/mcode" "$ref"; do
  TMPDIR="$skill_tmp" MCODE_BIN="$binary" bwrap \
    --die-with-parent --unshare-net --unshare-pid --ro-bind / / \
    --dev /dev --proc /proc --bind "$skill_tmp" "$skill_tmp" --chdir "$PWD" \
    python3 -B tests/test_skills.py -v \
      Skills.test_only_the_selected_body_reaches_the_model \
      Skills.test_catalog_is_absent_in_lightweight_mode \
      Skills.test_explicit_external_priority \
      Skills.test_disable_external_keeps_profile_skills || exit 1
done
rmdir "$skill_tmp"
```

The comparison checks the required tool argument, which catalog names are visible, which Markdown remains undisclosed, the exact selected tool result including its encoded location and resolved profile path, and the absence of the tool and body in lightweight mode. It tolerates a name-only entry when upstream's description budget runs out. The two clients place their catalogs in different request fields. Upstream also inserts reminder messages, including a slash reminder in the observed lightweight request. Blood preloads explicitly invoked skills in standard text prompts and skips them in lightweight mode. Direct substitution, local plugin selection and stricter link handling have separate native checks.

Reference sources include the pinned [registry](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/agent-modules/skills/src/registry.ts), [source roots](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/local-runtime-v2/src/service/skill/registry/roots.ts), [skill tool](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/agent-tools/src/desktop/local-skill.ts) and [plugin readers](https://github.com/MiniMax-AI/minimax-code/blob/17405ed74dc78f592f16e0e486ec6330f31879fc/packages/local-runtime-v2/src/service/plugin-system/plugin/package/package-readers.ts).
