import {test} from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync, writeFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import structuredExploration from '../extensions/exploration-structured.js';

test('strict schema augments both wire protocols without changing tools, stream or thinking', () => {
  const folder=mkdtempSync(join(tmpdir(),'planner-schema-'));
  const keys=['MR_EXPLORATION_SCHEMA','MR_EXPLORATION_SCHEMA_NAME'];
  const before=Object.fromEntries(keys.map(k=>[k,process.env[k]]));
  try {
    const schema={type:'object',properties:{tasks:{type:'array',items:{type:'string'}}},required:['tasks'],additionalProperties:false};
    const path=join(folder,'schema.json');writeFileSync(path,JSON.stringify(schema));
    Object.assign(process.env,{MR_EXPLORATION_SCHEMA:path,MR_EXPLORATION_SCHEMA_NAME:'mr_review_planner'});
    let handler;
    structuredExploration({on(event,callback){assert.equal(event,'before_provider_request');handler=callback;}});
    // This must be a startup snapshot, not a mutable file reread between turns.
    writeFileSync(path,'{}');
    const shared={stream:true,tools:[{type:'function',name:'dispatch_exploration'}],tool_choice:'auto',
      enable_thinking:true,reasoning_effort:'high',chat_template_kwargs:{enable_thinking:true}};
    const chat={...shared,messages:[{role:'user',content:'review'}]};
    const chatResult=handler({payload:chat});
    assert.deepEqual(chatResult,{...chat,response_format:{type:'json_schema',json_schema:{name:'mr_review_planner',strict:true,schema}}});
    assert.equal(chat.response_format,undefined);
    const responses={...shared,input:[{role:'user',content:'review'}],text:{verbosity:'low'}};
    const responsesResult=handler({payload:responses});
    assert.deepEqual(responsesResult,{...responses,text:{verbosity:'low',format:{type:'json_schema',name:'mr_review_planner',strict:true,schema}}});
    assert.equal(responses.text.format,undefined);
    assert.throws(()=>handler({payload:null}),/request payload/);
  } finally {
    rmSync(folder,{recursive:true,force:true});
    for(const key of keys){if(before[key]===undefined)delete process.env[key];else process.env[key]=before[key];}
  }
});
