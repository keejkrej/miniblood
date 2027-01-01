// One process per tool call. All endpoint selection stays outside model input.
const { execFileSync } = require('node:child_process');
const { randomUUID, createHash } = require('node:crypto');
const fs = require('node:fs');
const { homedir } = require('node:os');
const { resolve, relative, join, isAbsolute, sep, dirname } = require('node:path');
const { fetch: request } = require('undici');
const { validateRuntimeToolInput, toolResultIsError } = require('@mavis/agent-core/tools');
const { DesktopMatrixClient } = require('@desktop/matrix-client.ts');
const { DesktopMatrixMediaClient } = require('@desktop/matrix-media-client.ts');
const { buildDesktopMatrixRuntimeTools } = require('@desktop/matrix-tools.ts');
const { DesktopSpaceDriveBackend } = require('@desktop/space-drive-backend.ts');
const { buildSpaceTools } = require('@space/tools.ts');
const { nodeFsSpaceLocalFileAccess } = require('@space/local-files.ts');

const origins = { cn: 'https://code.minimax.cn', en: 'https://code.minimax.io' };

// Space normally keeps previews in process memory. Carry a preview across
// worker invocations, and atomically claim it before any destructive call.
function confirmations(dir) {
  function file(token, session) {
    return join(dir, createHash('sha256').update(JSON.stringify([session, token])).digest('hex'));
  }
  return {
    issue(token, record, now) {
      fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
      for (const name of fs.readdirSync(dir)) {
        if (!/^[a-f0-9]{64}$/.test(name)) continue;
        const path = join(dir, name);
        const info = fs.lstatSync(path, { throwIfNoEntry: false });
        if (info && info.mtimeMs + 1800000 < now) fs.rmSync(path, { force: true });
      }
      fs.writeFileSync(file(token, record.sessionId), JSON.stringify(record), { flag: 'wx', mode: 0o600 });
    },
    consume(token, session, now) {
      const claim = join(dir, randomUUID());
      try { fs.renameSync(file(token, session), claim); }
      catch { return undefined; }
      try {
        const record = JSON.parse(fs.readFileSync(claim, 'utf8'));
        if (record.sessionId === session && record.expires_at > now) return record;
      } finally { fs.unlinkSync(claim); }
    },
  };
}

function localPath(root, path) {
  const full = resolve(root, path);
  const rel = relative(root, full);
  if (isAbsolute(rel) || rel.split(sep).includes('..')) throw Error('Outside workspace');
  let current = root;
  for (const part of rel.split(sep)) {
    if (['.git', '.minimax', '.ssh', '.aws'].includes(part) || part.startsWith('.minimax-'))
      throw Error('Private directory');
    current = join(current, part);
    const info = fs.lstatSync(current, { throwIfNoEntry: false });
    if (info && (!info.isDirectory() && (!info.isFile() || info.nlink > 1))) throw Error('Unsafe path');
  }
  return full;
}

// The image service can return JPEG even when the requested path ends in .png.
// Preserve the requested path and use the actual encoding on the next upload.
function imageType(path) {
  const fd = fs.openSync(path, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
  try {
    const header = Buffer.alloc(12);
    const size = fs.readSync(fd, header);
    if (size >= 3 && header.readUIntBE(0, 3) === 0xffd8ff) return 'image/jpeg';
    if (header.toString('hex', 0, 8) === '89504e470d0a1a0a') return 'image/png';
    if (header.toString('ascii', 0, 4) === 'RIFF' && header.toString('ascii', 8) === 'WEBP') return 'image/webp';
  } finally { fs.closeSync(fd); }
}

// A finished job can return a delivery error on the desktop gateway while
// mcode's connector already has the asset. Only retry the read, never a submit.
function matrixExecutor(gateway) {
  return {
    async postJson(path, body, signal, options) {
      const response = await gateway.postJson(path, body, signal, options);
      if (path !== '/matrix/api/v1/mcp/query_video_generation' ||
          (response.base_resp?.status_code || response.code) !== 503) return response;
      const { task_id, model } = body;
      try {
        const reply = await gateway.postGatewayJson('/minimax-cloud/api/v1/connectors/tools/call', {
          provider: 'matrix',
          provider_tool_name: 'matrix_query_video_generation',
          runtime_tool_name: 'connector__matrix__query_video_generation',
          arguments_json: JSON.stringify({ task_id, model }),
        }, signal, options?.timeoutMs);
        if (reply.base_resp?.status_code !== 0 || reply.is_error) return response;
        const video = JSON.parse(reply.result_json);
        if (video.code === 0 && video.status === 'succeeded' && video.task_id === task_id &&
            video.model === model && new URL(video.video_url).protocol === 'https:') {
          return { status: video.status, video_url: video.video_url };
        }
      } catch {
        // Keep the original error and task ID if the connector is unavailable.
      }
      return response;
    },
  };
}

function registry({ root, region, token, state, transport = request }) {
  const origin = origins[region];
  if (!Object.hasOwn(origins, region)) throw Error('Invalid region');
  const gateway = new DesktopMatrixClient({
    baseUrl: origin,
    authContext: { accessToken: token },
    fetchImpl: (url, init) => {
      const target = new URL(url);
      if (target.protocol !== 'https:' || (new Headers(init.headers).has('authorization') && target.origin !== origin))
        throw Error('Untrusted endpoint');
      return transport(url, { ...init, redirect: 'error' });
    },
  });
  const check = path => localPath(root, path);
  const media = new DesktopMatrixMediaClient(gateway);
  const matrix = buildDesktopMatrixRuntimeTools({
    workspaceRoot: root, executor: matrixExecutor(gateway),
    mediaClient: {
      uploadFile(path, opts) {
        check(path);
        const mimeType = /\.(jpe?g|png|webp)$/i.test(path) && fs.existsSync(path) && fs.statSync(path).isFile()
          ? imageType(path) : undefined;
        return media.uploadFile(path, mimeType ? { ...opts, mimeType } : opts);
      },
      async downloadToFile(url, path, opts) {
        const destination = check(path);
        const temp = join(dirname(destination), '.miniblood-' + randomUUID());
        try {
          const result = await media.downloadToFile(url, temp, opts);
          fs.renameSync(temp, check(destination));
          return result;
        } finally { fs.rmSync(temp, { force: true }); }
      },
    },
  });
  const files = nodeFsSpaceLocalFileAccess;
  const space = buildSpaceTools({
    backend: new DesktopSpaceDriveBackend(gateway),
    resolveLocalPath: async path => check(path),
    confirmations: confirmations(state),
    randomToken: randomUUID,
    localFiles: {
      ...files,
      kind: path => files.kind(check(path)),
      mkdirp: (path, signal) => files.mkdirp(check(path), signal),
      receive: opts => files.receive({ ...opts, destination: check(opts.destination) }),
      async send(opts) {
        const path = check(opts.local.realPath);
        if (!opts.prepared.upload_url) return files.send(opts);
        const reply = await opts.fetchImpl(opts.prepared.upload_url, {
          method: 'PUT', signal: opts.signal, body: await fs.openAsBlob(path),
          headers: { 'Content-Type': opts.prepared.content_type || opts.mimeType },
        });
        if (!reply.ok) throw Error('Object upload failed');
      },
    },
    fetchImpl: (url, init) => {
      if (new URL(url).protocol !== 'https:') throw Error('Untrusted transfer');
      // Space sends native FormData, so use the matching native fetch.
      return (transport === request ? fetch : transport)(url, { ...init, redirect: 'error' });
    },
  });
  return [...matrix.filter(t => t.def.name !== 'web_search'), ...space];
}

function catalog() {
  return registry({ root: process.cwd(), region: 'cn' }).map(({ def }) => ({
    type: 'function',
    function: {
      name: def.name,
      description: def.description.replace(/^Requires the "space" skill: .*?changes nothing\. /, ''),
      parameters: def.schema,
    },
  }));
}

const failure = content => ({ isError: true, content });

// Reject invalid destinations before submitting a paid generation request.
function checkOutputs(root, args) {
  for (const item of [args, ...(args.requests ?? []), ...(args.queries ?? [])]) {
    for (const path of [item.output_file_path, item.output_dir_path, ...(item.output_file_path_list ?? [])]) {
      if (path !== undefined) localPath(root, path);
    }
  }
}

async function execute(options, input) {
  const tool = registry(options).find(t => t.def.name === input.name);
  if (!tool || !input.session) return failure('Unknown tool or missing session.');
  const args = tool.def.prepareArguments?.(input.args) ?? input.args;
  const validation = validateRuntimeToolInput(tool.def.schema, args);
  if (!validation.valid) return failure('Invalid arguments: ' + (validation.issues ?? []).slice(0, 4).join(', '));
  try { checkOutputs(options.root, args); }
  catch { return failure('Choose an output path inside the workspace without links.'); }
  const ctx = { sessionId: input.session, turnId: randomUUID(), workspaceRoot: options.root };
  const result = await tool.impl.execute(ctx, args);
  if (input.name === 'query_video_generation' &&
      (result.details?.code === 503 || result.details?.status_code === 503)) {
    return failure(JSON.stringify({
      code: 503, task_id: args.task_id, model: args.model, output_file_path: args.output_file_path,
      message: 'Video delivery unavailable. Query the same task again later. Do not submit a new job.',
    }));
  }
  let content = result.text || result.content.filter(b => b.type === 'text').map(b => b.text).join('\n');
  if (result.details?.per_request) {
    const items = result.details.per_request.map(item => {
      if (['gen_videos', 'batch_text_to_video', 'batch_image_to_video'].includes(input.name) &&
          item.status === 'failed' && item.error?.startsWith('video result could not be read or decoded')) {
        return { ...item, error: 'MiniMax could not read or decode the generated video for delivery. No file was saved. Do not automatically resubmit.' };
      }
      if (input.name !== 'image_synthesize' || item.status !== 'downloaded') return item;
      return { ...item, mime_type: imageType(localPath(options.root, item.output_file_path)) };
    });
    content += '\n' + JSON.stringify(items);
  }
  if (!content || content.includes(options.token)) return failure('Invalid managed tool response.');
  const isError = toolResultIsError(result) || result.details?.total_succeeded === 0;
  return { isError, content: content.length > 96000 ? content.slice(0, 96000) + '\n[truncated]' : content };
}

async function main() {
  const region = process.argv[2];
  const helper = process.env.MINIBLOOD_OAUTH_HELPER;
  if (!Object.hasOwn(origins, region) || !helper || !isAbsolute(helper)) return failure('Missing managed login.');
  const input = JSON.parse(fs.readFileSync(0, 'utf8'));
  const root = fs.realpathSync(process.cwd());
  const state = join(homedir(), '.local/state/miniblood/confirmations', region);
  let token;
  try {
    token = execFileSync(helper, [region], { encoding: 'utf8', timeout: 30000, maxBuffer: 32768, stdio: ['ignore','pipe','ignore'] }).trim();
    if (!token || /\s/.test(token)) throw Error();
  } catch { return failure('MiniMax sign-in is unavailable. Run miniblood login.'); }
  return execute({ root, region, token, state }, input);
}

module.exports = { catalog, execute, confirmations, localPath };
if (require.main === module) {
  main().catch(() => failure('Managed tool failed. Check arguments, workspace paths and account access.'))
    .then(result => process.stdout.write(JSON.stringify(result)));
}
