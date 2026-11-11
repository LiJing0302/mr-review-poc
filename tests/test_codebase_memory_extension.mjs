import {test} from 'node:test';
import assert from 'node:assert/strict';
import extension from '../extensions/codebase-memory.js';

test('only read-only graph tools are exposed and other projects are blocked', () => {
  const prior={...process.env};
  try {
    Object.assign(process.env,{MR_CBM_PROJECT:'mr_test_head',MR_CBM_ROOT:'/repo/head',MR_CBM_BINARY:'/tmp/cbm',MR_CBM_CACHE:'/tmp/cache'});
    let config,handler; extension({registerMcpServer:(name,c)=>{assert.equal(name,'mr_cbm');config=c},on:(name,fn)=>{if(name==='tool_call')handler=fn}});
    assert.equal(config.exposure,'hidden');
    assert.equal(config.toolExposure.search_graph,'direct');
    assert.equal(config.toolExposure.index_repository,undefined);
    assert.equal(config.toolExposure.delete_project,undefined);
    assert.equal(handler({toolName:'mcp__mr_cbm__search_graph',input:{project:'mr_test_head'}}),undefined);
    assert.equal(handler({toolName:'mcp__mr_cbm__search_graph',input:{project:'mr_test_merge'}}).block,true);
    assert.equal(handler({toolName:'mcp__mr_cbm__search_graph',input:{}}).block,true);
  } finally { for(const key of ['MR_CBM_PROJECT','MR_CBM_ROOT','MR_CBM_BINARY','MR_CBM_CACHE']) {if(prior[key]===undefined)delete process.env[key];else process.env[key]=prior[key]} }
});
