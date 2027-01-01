# MiniMax media and Space worker

This optional worker bundles the MIT-licensed MiniMax Code 0.9.4 Desktop
tool implementations. Blood registers the schemas with the model, checks
permissions and launches a worker for each approved call. The worker uses the
same regional login helper as the model and returns text or JSON. Generated
files land in the current workspace. Space is the account's cloud Drive.
Bunny spaces stay local.

## Use

Start the installed launcher in a terminal and ask it to check your Space
quota or list available speech voices. In interactive `smart` and `ask`
modes, each call requires approval. Review the paths and prompts carefully.
Generation can spend credits, media inputs can leave the machine, and
Space changes affect the signed-in account. Treat download URLs as secrets.
The conversation can retain tool results, including temporary links.

- Images support `images_understand`, `image_synthesize`,
  `images_search_and_download` and `image_reverse_search`.
- Video supports `submit_video_generation`, `query_video_generation`,
  `gen_videos`, `batch_text_to_video`, `batch_image_to_video` and
  `videos_understand`. Query an existing task ID before submitting another job.
  If the desktop gateway returns delivery code 503, the worker queries the
  same task once through the official CLI's Matrix connector. This lookup
  never submits a new generation job.
- Audio supports `get_voice_list`, `batch_text_to_audio`, `batch_text_to_music`,
  `synthesize_speech`, `batch_synthesize_speech`, `audios_understand` and
  `transcribe_audio`.
- Space supports `space_list`, `space_stat`, `space_search`, `space_quota`,
  `space_download`, `space_download_url`, `space_upload`, `space_mkdir`,
  `space_move`, `space_rename`, `space_favorite` and `space_delete`.
  Deletion is permanent. The first call previews the impact. A second call
  requires a one-use token tied to the session and region for 30 minutes.
  The worker rechecks the affected items before deleting them.

Headless runs require `full` or `off`, which also permit shell commands and
other tools without prompting. Read-only, plan, review, lightweight, sandbox,
ACP, side conversations, child agents and sessions guarded by PreToolUse
hooks exclude this worker. API-key sessions also exclude it. The model
receives the tools directly without loading a separate Space skill.

The worker uses a fresh process for each call. There is no Desktop library
sync or persistent background job monitor. The CLI limits calls to the
remaining turn budget or 30 minutes, whichever is shorter. Interrupting a
local worker may leave a remote operation running. Check Space or the video
task status before retrying.

## Build and install on Linux

Use Node.js 22.19+ and npm. Set up the [OAuth helper](../../README.md)
before enabling tools. Use a trusted checkout of the pinned upstream code.
Run the following from this directory.

```sh
export MCODE_UPSTREAM=/absolute/path/to/minimax-code
test "$(git -C "$MCODE_UPSTREAM" rev-parse HEAD)" = 17405ed74dc78f592f16e0e486ec6330f31879fc || exit 1
npm ci --ignore-scripts
npm run build
npm test
sh install.sh
export MINIBLOOD_MANAGED_TOOLS="$HOME/.local/share/miniblood/managed-tools/managed"
```

Set that variable in the launcher alongside `MINIBLOOD_OAUTH_HELPER`.
The installation includes the Node executable, bundled worker, matching
schema catalog and license files. The worker selects the production China
or global gateway from the resolved model region. The helper is an absolute
executable path and receives only `cn` or `en`. Credentials travel by pipe.

`npm test` exercises the bundled tools with a simulated gateway and temporary
files. Run `python3 -B -m unittest discover -s tests -p test_managed.py`
from the repository root after building the CLI to check the native dispatch
and permission gates. Neither suite needs a real account.
