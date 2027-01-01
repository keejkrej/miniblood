// Load the pinned TypeScript SDK directly, without writing dist/ into its checkout.
import { readFileSync, writeSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { pathToFileURL } from 'node:url';

const job = JSON.parse(readFileSync(0, 'utf8'));
const source = pathToFileURL(job.packages + '/code-sdk/src/');
registerHooks({
  resolve(specifier, context, next) {
    // The TS source names relative imports by their future .js extension.
    if (context.parentURL?.startsWith(source.href) && specifier.startsWith('./')) {
      specifier = specifier.replace(/\.js$/, '.ts');
    }
    return next(specifier, context);
  },
});
const { MCode } = await import(new URL('index.ts', source));
const client = new MCode({ bin: job.bin, dataDir: job.data, configPath: job.config });
const options = { cwd: job.cwd, model: job.model, permission: job.permission };
const limits = { timeoutMs: 30_000, maxSteps: 8 };
if (job.resume) {
  const thread = client.resumeThread(job.resume, options);
  const stream = await thread.runStreamed(job.prompt, limits);
  const events = [];
  for await (const event of stream.events) {
    if (!events.length) writeSync(job.readyFd, '1');
    events.push(event);
  }
  console.log(JSON.stringify({ id: thread.id, events }));
} else {
  const thread = client.startThread(options);
  const turn = await thread.run(job.prompt, limits);
  console.log(JSON.stringify({ id: thread.id, response: turn.finalResponse, ...turn }));
}
