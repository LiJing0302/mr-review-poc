import {test} from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync, readFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
// Pi supplies TypeBox through its extension loader; this isolated hook test
// needs only a schema stub. Integration tests load the unmodified extension.
const source=readFileSync(new URL('../extensions/dispatch-exploration.js',import.meta.url),'utf8')
  .replace("import { Type } from '@sinclair/typebox';",'const Type={Object:()=>({}),Integer:()=>({}),String:()=>({}),Optional:()=>({}),Array:()=>({})};');
const {default:dispatch}=await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));

test('correction forces dispatch only on first request for both API shapes', async () => {
  const folder=mkdtempSync(join(tmpdir(),'dispatch-events-'));
  const keys=['MR_PLANNER_TIMING','MR_DISPATCH_REQUIRED_ONCE'];
  const previous=Object.fromEntries(keys.map(k=>[k,process.env[k]]));
  try {
    process.env.MR_PLANNER_TIMING=join(folder,'timing.jsonl');
    process.env.MR_DISPATCH_REQUIRED_ONCE='1';
    for (const chat of [true,false]) {
      const handlers={};
      dispatch({on(name,fn){handlers[name]=fn;},registerTool(){}});
      const tool=chat ? {type:'function',function:{name:'dispatch_exploration'}} : {type:'function',name:'dispatch_exploration'};
      const input=chat ? {messages:[],tools:[tool]} : {input:[],tools:[tool]};
      const result=await handlers.before_provider_request({payload:input});
      assert.deepEqual(result.tool_choice,chat ? {type:'function',function:{name:'dispatch_exploration'}} : {type:'function',name:'dispatch_exploration'});
      assert.equal(input.tool_choice,undefined);
      assert.equal(await handlers.before_provider_request({payload:input}),undefined);
      handlers.provider_stream_event({data:{choices:[{delta:{tool_calls:[{function:{arguments:'PRIVATE ARGUMENT'}}]},finish_reason:'tool_calls'}]}});
      await handlers.turn_end();
    }
    const output=readFileSync(process.env.MR_PLANNER_TIMING,'utf8');
    assert(!output.includes('PRIVATE ARGUMENT'));
    const records=output.trim().split('\n').map(JSON.parse);
    assert.equal(records.filter(x=>x.forcedDispatch).length,2);
    assert.equal(records.filter(x=>x.providerStream?.toolDeltas===1).length,2);
  } finally {
    rmSync(folder,{recursive:true,force:true});
    for(const k of keys){if(previous[k]===undefined)delete process.env[k];else process.env[k]=previous[k];}
  }
});
