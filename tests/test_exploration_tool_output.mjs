import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { limitGraphResult } from '../extensions/exploration-tool-output.js';

test('large graph result is previewed and recoverable without dropping evidence', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'review-graph-'));
  try {
    const text = 'symbol 中文\n'.repeat(1500);
    const event = { toolName: 'codegraph_explore', isError: false, content: [{type:'text',text}] };
    const output = await limitGraphResult(event, dir, 6000);
    const preview = output.content[0].text;
    assert.match(preview, /未完整展示/);
    assert.match(preview, /工具本身也可能限制结果/);
    const path = preview.match(/原文保存在 (.*?)（/)[1];
    assert.equal(await readFile(path, 'utf8'), text);
    assert.equal((await stat(path)).mode & 0o777, 0o600);
    assert.ok(preview.length < text.length);
  } finally { await rm(dir, {recursive:true,force:true}); }
});

test('preserves small, failed, non-graph, and unarchivable results', async () => {
  const event = {toolName:'codegraph_explore', isError:false, content:[{type:'text',text:'x'.repeat(7000)}]};
  assert.equal((await limitGraphResult(event, '/dev/null/no-directory')).details.mr_review_graph.archive_failed, true);
  assert.equal(await limitGraphResult({...event,isError:true}, '/tmp'), undefined);
  assert.equal(await limitGraphResult({...event,toolName:'read'}, '/tmp'), undefined);
  assert.equal((await limitGraphResult({...event,content:[{type:'text',text:'small'}]}, '/tmp')).details.mr_review_graph.previewed, false);
  assert.equal(await limitGraphResult({...event,content:[{type:'image'}]}, '/tmp'), undefined);
});
