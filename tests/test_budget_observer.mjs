import {test} from 'node:test';
import assert from 'node:assert/strict';
import observer from '../extensions/budget-observer.js';
import {mkdtempSync, readFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';

test('records top-level requests and tools without exposing payloads', async()=>{
  const before={...process.env}; const original=globalThis.fetch; const events=[]; const hooks={};
  try {
    Object.assign(process.env,{MR_BUDGET_ENDPOINT:'http://test/budget',MR_BUDGET_TOKEN:'secret',MR_BUDGET_AGENT:'T1'});
    globalThis.fetch=async (_url,options)=>{events.push(JSON.parse(options.body));return {ok:true};};
    observer({on(name,fn){hooks[name]=fn;}});
    await hooks.before_provider_request({payload:{secret:'private'}});
    await hooks.tool_call({toolName:'bash',input:{command:'private'}});
    await hooks.tool_call({parentToolCallId:'nested',toolName:'read'});
    await hooks.tool_execution_end({result:{content:[{text:'private'}]}});
    assert.deepEqual(events.map(x=>x.event),['model_request','tool_call','tool_output']);
    assert(!JSON.stringify(events).includes('private'));
  } finally {globalThis.fetch=original;for(const k of ['MR_BUDGET_ENDPOINT','MR_BUDGET_TOKEN','MR_BUDGET_AGENT'])before[k]===undefined?delete process.env[k]:process.env[k]=before[k];}
});

test('records rejected telemetry without leaking request contents', async()=>{
  const keys=['MR_BUDGET_ENDPOINT','MR_BUDGET_TOKEN','MR_BUDGET_AGENT','MR_BUDGET_FAILURE_LOG','MR_BUDGET_PHASE'];
  const before=Object.fromEntries(keys.map(k=>[k,process.env[k]]));
  const original=globalThis.fetch, hooks={}, dir=mkdtempSync(join(tmpdir(),'budget-test-'));
  try {
    const log=join(dir,'failure.log');
    Object.assign(process.env,{MR_BUDGET_ENDPOINT:'http://test/budget',MR_BUDGET_TOKEN:'secret',
      MR_BUDGET_AGENT:'agent-1',MR_BUDGET_FAILURE_LOG:log,MR_BUDGET_PHASE:'format'});
    globalThis.fetch=async()=>({ok:false});
    observer({on(name,fn){hooks[name]=fn;}});
    await hooks.before_provider_request({payload:{secret:'private'}});
    assert.equal(readFileSync(log,'utf8'),'model_request\n');
  } finally {
    globalThis.fetch=original;for(const k of keys)before[k]===undefined?delete process.env[k]:process.env[k]=before[k];
    rmSync(dir,{recursive:true,force:true});
  }
});
