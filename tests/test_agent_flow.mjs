import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

class Element {
  constructor(tag='div'){this.tag=tag;this.children=[];this.className='';this.dataset={};this.textContent='';this.attrs={};this.classList={add:(s)=>{this.className+=' '+s},toggle:(s,on)=>{this.hidden=on}};}
  append(...items){this.children.push(...items)}
  replaceChildren(...items){this.children=[...items]}
  setAttribute(k,v){this.attrs[k]=v}
  querySelectorAll(){return []}
}
function collect(e){return [e,...e.children.flatMap(collect)]}
function setup(){
  const html=readFileSync(new URL('../dashboard/index.html',import.meta.url),'utf8');
  const body=html.slice(html.indexOf('function renderAgentFlow(multi){'),html.indexOf('\nfunction renderReview()'));
  const elements=Object.fromEntries(['agentWorkspace','agentMap','agentDetail','agentCount'].map(k=>[k,new Element()]));
  const context={current:{id:'d-1',metadata:{},stages:{'head-exploration':{agent_catalog:{directions:[{id:'data_flow',name:'数据与状态流',responsibility:'数据职责'},{id:'call_chain',name:'调用与行为链'},{id:'custom',name:'仓库专属'}]}}}},agentRunId:null,agentSeen:new Set(),agentSelected:'planner',agentRenderKey:'',labels:{pending:'等待中',running:'运行中',queued:'排队中',completed:'已完成',interrupted:'已中断',not_started_interrupted:'中断前未启动'},Set,JSON,Array,
    $:id=>elements[id],stageState:()=> 'running',setText:(id,v)=>{elements[id].textContent=v},pretty:v=>JSON.stringify(v),
    el:(tag,cls,text)=>{let e=new Element(tag);e.className=cls||'';if(text!==undefined)e.textContent=String(text);return e},
    sectionField:(parent,label,value)=>{if(value!==undefined&&value!==null){let e=new Element();e.textContent=label+': '+value;parent.append(e)}}};
  vm.createContext(context);vm.runInContext(body,context);return {context,elements};
}
test('all directions are visible and dispatched tasks appear under their direction',()=>{
 const {context:c,elements:e}=setup();c.renderAgentFlow(true);
 let text=collect(e.agentMap).map(x=>x.textContent);for(const name of ['数据与状态流','调用与行为链','仓库专属'])assert.ok(text.includes(name));
 c.current.stages['head-exploration'].artifacts={'exploration-progress.json':{planner:{status:'running'},concurrency:3,tasks:[{id:'T1',direction_id:'call_chain',status:'running',question:'检查调用方'},{id:'T2',direction_id:'call_chain',status:'queued',question:'检查返回值'}]}};
 c.renderAgentFlow(true);let groups=collect(e.agentMap).filter(x=>x.className.includes('agent-group')&&!x.className.includes('agent-group-tasks'));
 assert.equal(groups.length,4);let group=groups.find(x=>collect(x).some(y=>y.textContent==='调用与行为链'));let groupText=collect(group).map(x=>x.textContent);
 assert.ok(groupText.includes('T1'));assert.ok(groupText.includes('T2'));assert.ok(groupText.includes('排队中'));
 assert.ok(group.className.includes('new-dispatch'));
 let task=collect(group).find(x=>x.tag==='button'&&collect(x).some(y=>y.textContent==='T2'));task.onclick();assert.equal(c.agentSelected,'T2');assert.ok(collect(e.agentDetail).some(x=>x.textContent.includes('检查返回值')));
});
test('historical tasks with missing catalog remain visible',()=>{
 const {context:c,elements:e}=setup();c.current.stages['head-exploration']={artifacts:{'exploration-progress.json':{tasks:[{id:'T9',direction_id:'legacy',status:'completed'}]}}};c.renderAgentFlow(true);
 let text=collect(e.agentMap).map(x=>x.textContent);assert.ok(text.includes('legacy'));assert.ok(text.includes('T9'));
});
test('interrupted tasks never display their direction as completed and show saved records',()=>{
 const {context:c,elements:e}=setup();c.stageState=()=> 'interrupted';
 c.current.stages['head-exploration'].artifacts={
   'exploration-progress.json':{tasks:[{id:'T1',direction_id:'call_chain',status:'not_started_interrupted'}]},
   'exploration-incomplete.json':{accepted_records:[{task_id:'T1',records:[{item:{text:'已保存限制'}}]}]}};
 c.renderAgentFlow(true);
 let groups=collect(e.agentMap).filter(x=>x.className.includes('agent-group')&&!x.className.includes('agent-group-tasks'));
 let group=groups.find(x=>collect(x).some(y=>y.textContent==='调用与行为链'));
 assert.ok(collect(group).some(x=>x.textContent==='已中断'));
 assert.ok(collect(group).some(x=>x.textContent==='中断前未启动'));
 let task=collect(group).find(x=>x.tag==='button'&&collect(x).some(y=>y.textContent==='T1'));task.onclick();
 assert.ok(collect(e.agentDetail).some(x=>x.textContent.includes('已保存限制')));
});
test('all configured shadow dimensions are collected by scope',()=>{
 const html=readFileSync(new URL('../dashboard/index.html',import.meta.url),'utf8');
 const helper=html.slice(html.indexOf('function readShadowBudget(){'),html.indexOf("\n$('form').onsubmit"));
 const values={'budget-planner-elapsed_seconds':'20','budget-worker-tool_calls':'10','budget-global-model_requests':'30'};
 const c={$:id=>({value:values[id]||''}),Object,Number};vm.createContext(c);vm.runInContext(helper,c);
 assert.equal(JSON.stringify(c.readShadowBudget()),JSON.stringify({planner:{elapsed_seconds:20},worker:{tool_calls:10},global:{model_requests:30}}));
 for(const scope of ['planner','worker','global'])for(const dim of ['model_requests','tool_calls','tool_output_bytes','elapsed_seconds'])assert.ok(html.includes(`id="budget-${scope}-${dim}"`));
});
