import { build } from 'esbuild';
import { copyFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { createRequire } from 'node:module';

if (!process.env.MCODE_UPSTREAM) throw new Error('Set MCODE_UPSTREAM to the pinned MiniMax Code checkout.');
const src = resolve(process.env.MCODE_UPSTREAM, 'packages');
await build({
  entryPoints: ['worker.js'],
  outfile: 'dist/worker.cjs',
  bundle: true,
  platform: 'node',
  target: 'node22.19',
  format: 'cjs',
  nodePaths: [resolve('node_modules')],
  alias: {
    '@mavis/agent-core': resolve(src, 'agent-core/src'),
    '@mavis/protocol': resolve(src, 'protocol/src'),
    '@mavis/shared': resolve(src, 'shared/src'),
    '@desktop': resolve(src, 'agent-tools/src/desktop'),
    '@space': resolve(src, 'agent-tools/src/space'),
  },
});
const { catalog } = createRequire(import.meta.url)('./dist/worker.cjs');
const tools = catalog();
if (new Set(tools.map(t => t.function.name)).size !== 29) throw new Error('Unexpected tool inventory');
writeFileSync('dist/managed.json', JSON.stringify(tools));
copyFileSync(resolve(src, '../LICENSE'), 'dist/LICENSE-minimax-code');
for (const name of ['undici', 'typebox', '@sinclair/typebox', 'zod']) {
  copyFileSync(resolve('node_modules', name, name.includes('typebox') ? 'license' : 'LICENSE'), 'dist/LICENSE-' + name.replace('/', '-'));
}
