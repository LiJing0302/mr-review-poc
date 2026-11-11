import {test} from 'node:test';
import assert from 'node:assert/strict';
import {fileURLToPath} from 'node:url';
import {createRequire} from 'node:module';

// Match Pi's legacy TypeBox alias when loading extension modules.
const piRequire=createRequire(import.meta.resolve('@earendil-works/pi-coding-agent'));
const {createJiti}=piRequire('jiti');
const jiti=createJiti(import.meta.url,{moduleCache:false,alias:{'@sinclair/typebox':piRequire.resolve('typebox')}});
const extension=await jiti.import(fileURLToPath(new URL('../extensions/task-exploration.js',import.meta.url)),{default:true});

test('thrown graph failure is stored and reused as an error without executing again', async () => {
  const keys=['MR_TASK_ENDPOINT','MR_TASK_TOKEN','MR_TASK_SCHEMA','MR_TASK_GRAPH_AVAILABLE','MR_CBM_PROJECT','MR_TASK_ROOT'];
  const before=Object.fromEntries(keys.map(k=>[k,process.env[k]]));
  const originalFetch=globalThis.fetch;
  try {
    Object.assign(process.env,{MR_TASK_ENDPOINT:'http://unused/task/T1',MR_TASK_TOKEN:'test',
      MR_TASK_SCHEMA:fileURLToPath(new URL('../extensions/exploration-schema.json',import.meta.url)),
      MR_TASK_GRAPH_AVAILABLE:'1',MR_TASK_ROOT:'/fixed/repo'});
    delete process.env.MR_CBM_PROJECT;
    const tools=new Map();extension({on(){},registerTool(tool){tools.set(tool.name,tool);}});
    let saved,executions=0;const actions=[];
    globalThis.fetch=async (_url,options)=>{
      const body=JSON.parse(options.body);actions.push(body.action);
      let response;
      if(body.action==='graph_lookup')response=saved?{cached:true,evidence:saved}:{cached:false};
      else {
        assert.equal(body.action,'graph_store');assert.equal(body.result.isError,true);
        assert.match(body.result.content[0].text,/backend unavailable/);
        saved={id:'Efailed',kind:'graph',is_error:true,text:body.result.content[0].text};response=saved;
      }
      return {ok:true,json:async()=>response};
    };
    const graph=tools.get('review_graph');
    const params={operation:'symbol',query:'consumer',evidence_id:'Esource',reason:'核查具体调用'};
    const ctx={executeTool:async()=>{executions++;throw new Error('backend unavailable');}};
    const first=await graph.execute('1',params,undefined,undefined,ctx);
    const second=await graph.execute('2',params,undefined,undefined,ctx);
    assert.equal(first.isError,true);assert.equal(second.isError,true);
    assert.equal(executions,1);assert.deepEqual(actions,['graph_lookup','graph_store','graph_lookup']);
  } finally {
    globalThis.fetch=originalFetch;
    for(const key of keys){if(before[key]===undefined)delete process.env[key];else process.env[key]=before[key];}
  }
});
