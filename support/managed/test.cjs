const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { tmpdir } = require('node:os');
const { join } = require('node:path');
const { catalog, execute } = require('./dist/worker.cjs');

const token = 'fixture-bearer-only';
const blob = 'https://storage.example/file.png';
const node = { node_id: '123', node_type: 2, name: 'file.png', size_bytes: 3, updated_at: 21 };
const data = { file_path: 'file.png' };
const media = {
  images_understand: { image_info: [data] },
  image_synthesize: { requests: [{ prompt: 'cat', output_file_path: 'image.png' }] },
  images_search_and_download: { queries: [{ query: 'cat', output_dir_path: 'images' }] },
  image_reverse_search: { image_file_path: 'file.png', output_file_path: 'result.md' },
  submit_video_generation: { model: 'MiniMax-H3', prompt: 'cat', duration: 6 },
  query_video_generation: { task_id: '123', model: 'MiniMax-H3', output_file_path: 'query.mp4' },
  gen_videos: { requests: [{ prompt: 'cat', output_file_path: 'gen.mp4' }] },
  batch_text_to_video: { prompt_list: ['cat'], output_file_path_list: ['movie.mp4'] },
  batch_image_to_video: { image_file_path_list: ['file.png'], output_file_path_list: ['clip.mp4'] },
  get_voice_list: {},
  batch_text_to_audio: { requests: [{ text: 'test', output_file_path: 'audio.mp3' }] },
  batch_text_to_music: { requests: [{ prompt: 'test', output_file_path: 'music.mp3' }] },
  synthesize_speech: { text: 'test', output_file_path: 'speech.mp3' },
  batch_synthesize_speech: { requests: [{ text: 'test', output_file_path: 'voice.mp3' }] },
  audios_understand: { audio_info: [{ file_path: 'in.mp3' }] },
  videos_understand: { video_info: [{ file_path: 'in.mp4' }] },
  transcribe_audio: { audio_info: { file_path: 'in.mp3' } },
};
const target = { node_id: node.node_id };
const space = {
  space_quota: {}, space_list: { limit: '2' }, space_stat: target,
  space_search: { keyword: 'file' }, space_download_url: target,
  space_download: { ...target, local_path: 'out.png' },
  space_upload: { local_path: 'file.png', to_folder: '/' },
  space_mkdir: { space_path: '/folder' }, space_move: { ...target, to_folder: '/folder' },
  space_rename: { ...target, new_name: 'other.png' },
  space_favorite: { node_ids: ['123'], favorited: true }, space_delete: target,
};

function fixture(t) {
  const root = fs.mkdtempSync(join(tmpdir(), 'miniblood-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  for (const name of ['file.png', 'in.mp3', 'in.mp4']) fs.writeFileSync(join(root, name), 'abc');
  const log = [];
  const options = { root, state: join(root, 'state'), region: 'cn', token, transport: async (url, init) => {
    const { origin, pathname } = new URL(url);
    log.push({ url, init });
    if (origin === 'https://storage.example') return new Response('abc');
    if (pathname.endsWith('/get_upload_url')) return Response.json({ put_url: blob, cdn_url: blob });
    if (pathname.includes('/mcp/')) return Response.json({
      code: 0, status: 'succeeded', task_id: '123', video_url: blob, output_url: blob,
      results: [{ images: [{ image_url: blob }] }],
      success_items: [{ output_file: 'slot_0.mp4', output_url: blob }],
    });
    const folder = { ...node, name: 'folder', node_id: '456', node_type: 1 };
    return Response.json({
      node: pathname.endsWith('/folder') || pathname.endsWith('/by-path') ? folder : node,
      nodes: [node], results: [{ ...target, status_code: 0 }], download_url: blob,
      affected_file_count: 1, affected_size_bytes: 3,
      node_id: '123', upload_id: 'upload',
      upload_instruction: { method: 'POST', url: blob, form_fields: { key: 'demo' } },
    });
  }};
  return { root, log, options, call: (name, args, session = 'one') => execute(options, { name, args, session }) };
}

test('published catalog exactly matches the tested tool names', () => {
  assert.deepEqual(catalog().map(t => t.function.name).sort(), Object.keys({ ...space, ...media }).sort());
  assert.equal(catalog().some(t => t.function.description.includes('Requires the "space" skill')), false);
});

for (const [name, args] of Object.entries({ ...media, ...space })) {
  test(name, async t => {
    const { call, log, root } = fixture(t);
    const result = await call(name, args);
    assert.equal(result.isError, false, result.content);
    assert.ok(log.length);
    for (const { url, init } of log) {
      const storage = url.startsWith('https://storage.example/');
      assert.ok(storage || url.startsWith('https://code.minimax.cn/'));
      assert.equal(new Headers(init.headers).get('authorization'), storage ? null : 'Bearer ' + token);
      assert.equal(init.redirect, 'error');
    }
    if (media[name]) {
      const endpoint = name === 'transcribe_audio' ? 'listen_audio' : name;
      assert.ok(log.some(r => r.url.endsWith('/mavis/api/v1/mcp/' + endpoint)));
    }
    const output = args.output_file_path || args.requests?.[0].output_file_path || args.output_file_path_list?.[0]
      || (name === 'space_download' && args.local_path) || (name === 'images_search_and_download' && 'images/0.png');
    if (output && !output.endsWith('.md')) assert.equal(fs.readFileSync(join(root, output), 'utf8'), 'abc');
    if (name === 'space_upload') {
      assert.ok(log.some(r => r.url === blob && r.init.method === 'POST'));
      assert.ok(log.at(-1).url.endsWith('upload/commit'));
    }
  });
}

test('delete requires a preview, matching session and one-time confirmation', async t => {
  const { call, log } = fixture(t);
  const preview = JSON.parse((await call('space_delete', target)).content);
  assert.equal(preview.status, 'confirm_required');
  const args = { ...target, confirm_token: preview.confirm_token };
  assert.ok((await call('space_delete', args, 'two')).isError);
  const deletes = () => log.filter(r => r.init.method === 'DELETE' && !r.url.includes('dry_run')).length;
  assert.equal(deletes(), 0);
  assert.equal(JSON.parse((await call('space_delete', args)).content).status, 'deleted');
  assert.ok((await call('space_delete', args)).isError);
  assert.equal(deletes(), 1);
});

test('reject invalid arguments and unsafe paths before a paid request', async t => {
  const { call, log, root } = fixture(t);
  assert.ok((await call('synthesize_speech', {})).isError);
  assert.ok((await call('synthesize_speech', { text: 'test', output_file_path: '../escape' })).isError);
  fs.symlinkSync(tmpdir(), join(root, 'link'), 'junction');
  assert.ok((await call('image_synthesize', { requests: [{ prompt: 'x', output_file_path: 'link/foo.png' }] })).isError);
  assert.ok((await call('space_upload', { local_path: '../escape' })).isError);
  assert.equal(log.length, 0);
});

test('a large media input goes to a signed PUT without a bearer token', async t => {
  const { root, call, log } = fixture(t);
  fs.writeFileSync(join(root, 'file.png'), Buffer.alloc(700 * 1024));
  const result = await call('images_understand', media.images_understand);
  assert.equal(result.isError, false, result.content);
  assert.ok(log[0].url.endsWith('/get_upload_url'));
  assert.equal(log[1].url, blob);
  assert.equal(log[1].init.method, 'PUT');
  assert.equal(new Headers(log[1].init.headers).get('authorization'), null);
  assert.ok(log[2].init.body.includes(blob));
  await log[1].init.body.cancel();
});

test('JPEG saved to a requested PNG path keeps its actual MIME type on reuse', async t => {
  const { call, options, log } = fixture(t);
  const original = options.transport;
  options.transport = (url, init) => url === blob
    ? new Response(Buffer.from([0xff, 0xd8, 0xff, 0xe1])) : original(url, init);
  const result = await call('image_synthesize', media.image_synthesize);
  assert.match(result.content, /"mime_type":"image\/jpeg"/);
  await call('batch_image_to_video', { ...media.batch_image_to_video, image_file_path_list: ['image.png'] });
  assert.equal(JSON.parse(log.at(-1).init.body).image_list[0].mime_type, 'image/jpeg');
});

test('a failed signed Space PUT never commits an upload', async t => {
  const { options, call } = fixture(t);
  const seen = [];
  options.transport = async (url, init) => {
    seen.push(url);
    if (url === blob) {
      assert.equal(init.method, 'PUT');
      assert.equal(await init.body.text(), 'abc');
      assert.equal(new Headers(init.headers).get('authorization'), null);
      return new Response('unavailable', { status: 503 });
    }
    return Response.json({ node_id: '123', upload_id: 'upload', upload_url: blob });
  };
  assert.ok((await call('space_upload', space.space_upload)).isError);
  assert.equal(seen.length, 2);
  assert.equal(seen[1], blob);
});

test('global gateway selection and credential redaction', async t => {
  const { options, call } = fixture(t);
  options.region = 'en';
  let endpoint;
  options.transport = async url => {
    endpoint = url;
    return Response.json({ code: 0, voices: [token] });
  };
  const response = await call('get_voice_list', {});
  assert.equal(endpoint, 'https://code.minimax.io/mavis/api/v1/mcp/get_voice_list');
  assert.equal(response.isError, true);
  assert.ok(!response.content.includes(token));
});

test('delivery failures preserve the task ID without resubmitting or exposing upstream messages', async t => {
  const { options, call } = fixture(t);
  const requests = [];
  options.transport = async url => {
    requests.push(url);
    return Response.json({ code: 503, status: 'succeeded', base_resp: { status_code: 0 }, message: token });
  };
  const reply = await call('query_video_generation', media.query_video_generation);
  assert.ok(reply.isError);
  assert.equal(JSON.parse(reply.content).task_id, '123');
  assert.equal(requests.length, 2);
  assert.ok(requests[0].endsWith('/query_video_generation'));
  assert.ok(requests[1].endsWith('/connectors/tools/call'));
});

for (const taskId of ['123', 'wrong']) {
  test('connector delivery checks the original video task ID ' + taskId, async t => {
    const { root, options, call } = fixture(t);
    const requests = [];
    options.transport = async (url, init) => {
      requests.push({ url, init });
      if (url === blob) return new Response('video');
      if (url.endsWith('/query_video_generation')) return Response.json({ code: 503 });
      return Response.json({
        base_resp: { status_code: 0 }, is_error: false,
        result_json: JSON.stringify({
          code: 0, status: 'succeeded', task_id: taskId, model: 'MiniMax-H3', video_url: blob,
        }),
      });
    };
    const result = await call('query_video_generation', media.query_video_generation);
    const match = taskId === '123';
    assert.equal(result.isError, !match, result.content);
    assert.equal(requests.length, match ? 3 : 2);
    assert.equal(requests[1].url, 'https://code.minimax.cn/minimax-cloud/api/v1/connectors/tools/call');
    const body = JSON.parse(requests[1].init.body);
    assert.equal(body.runtime_tool_name, 'connector__matrix__query_video_generation');
    assert.deepEqual(JSON.parse(body.arguments_json), { task_id: '123', model: 'MiniMax-H3' });
    assert.ok(!result.content.includes(blob));
    const path = join(root, 'query.mp4');
    assert.equal(fs.existsSync(path), match);
    if (match) {
      assert.equal(new Headers(requests[2].init.headers).get('authorization'), null);
      assert.equal(fs.readFileSync(path, 'utf8'), 'video');
    } else assert.equal(JSON.parse(result.content).task_id, '123');
  });
}

test('a video delivery error is distinct from a missing local input', async t => {
  const { options, call } = fixture(t);
  options.transport = async () => Response.json({
    code: 0, failed_items: [{ output_file: 'slot_0.mp4', error_msg: 'video result could not be read or decoded; upload a file' }],
  });
  const reply = await call('gen_videos', media.gen_videos);
  assert.ok(reply.isError);
  assert.match(reply.content, /Do not automatically resubmit/);
  assert.ok(!reply.content.includes('upload a file'));
});
