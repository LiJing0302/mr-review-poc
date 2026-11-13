import { Type } from '@sinclair/typebox';
import { readFileSync, appendFileSync, mkdirSync, writeFileSync } from 'node:fs';
import { randomUUID } from 'node:crypto';
import { join } from 'node:path';

// Only these model-facing tools are active. Graph implementations remain callable
// behind review_graph, where task provenance and result reuse are enforced.
export default function taskExploration(pi) {
  const endpoint = process.env.MR_TASK_ENDPOINT;
  const token = process.env.MR_TASK_TOKEN;
  let closed = false;
  const timing = (type, extra = {}) => appendFileSync(process.env.MR_TASK_TIMING,
    JSON.stringify({type, at:Date.now(), ...extra})+'\n', {mode:0o600});
  pi.on('before_provider_request', () => timing('request_start'));
  pi.on('after_provider_response', () => timing('response_headers'));
  pi.on('turn_end', () => timing('turn_end'));
  pi.on('tool_execution_end', event => {
    if (!event.parentToolCallId) timing('tool_end', {output_bytes:Buffer.byteLength(JSON.stringify(event.result || {}),'utf8')});
  });
  const warningMs = Number(process.env.MR_TASK_TIMEOUT || 900) * Number(process.env.MR_TASK_WARNING_RATIO || 0.8) * 1000;
  const warning = setTimeout(() => {
    if (!closed) {
      timing('budget_warning');
      pi.sendUserMessage('任务时间即将达到上限：停止扩大搜索，检查追加线索，并根据已有证据调用 finish_exploration；无法确认的内容列入未完成范围。', {deliverAs:'steer'});
    }
  }, warningMs);
  warning.unref();

  async function request(data, signal) {
    if (closed) throw new Error('任务已闭合，不能继续探索');
    const response = await fetch(endpoint, {method:'POST', signal,
      headers:{'content-type':'application/json','authorization':`Bearer ${token}`},
      body:JSON.stringify(data)});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || '证据请求失败');
    return result;
  }
  const result = data => ({content:[{type:'text',text:JSON.stringify(data)}],details:{evidence:data}});
  pi.registerTool({name:'check_task_updates',label:'领取追加线索',
    description:'领取 Agent 1 追加到本任务的同一影响链线索；须逐条处理并提交结论。',
    parameters:Type.Object({}, {additionalProperties:false}),
    async execute(_id,_params,signal){return result(await request({action:'updates'},signal));}});
  pi.registerTool({name:'read_review_source', label:'读取任务源码',
    description:'读取固定快照中已建立关系的源码（每次最多100行/6000字符）；初始片段已提供，重复读取只返回证据引用。',
    parameters:Type.Object({file:Type.String(),start_line:Type.Optional(Type.Integer({minimum:1})),
      line_count:Type.Optional(Type.Integer({minimum:1,maximum:100}))},{additionalProperties:false}),
    async execute(_id, params, signal) { return result(await request({action:'read',...params},signal)); }});
  pi.registerTool({name:'read_task_diff',label:'读取本任务差异分页',
    description:'按需读取固定 MR 中指定变更文件的 diff 分页；不传 file 时读取任务主文件。内容是固定快照资料，不代表父 Agent 已审查。',
    parameters:Type.Object({page:Type.Integer({minimum:1}),file:Type.Optional(Type.String())},{additionalProperties:false}),
    async execute(_id,params,signal){return result(await request({action:'diff',...params},signal));}});
  pi.registerTool({name:'search_review_references',label:'查找已观察到的引用',
    description:'仅搜索所引用证据中出现的确切符号。默认限定已建立关系的文件；全仓搜索须有实际声明、导入、JSX引用或已导入符号上的成员访问依据；普通同名字段不能广搜。结果只用于定位，须核实关系；最多20项，截断不能证明完整覆盖。',
    parameters:Type.Object({symbol:Type.String({minLength:3,maxLength:120}),evidence_id:Type.String(),
      scope:Type.Optional(Type.Union([Type.Literal('known_paths'),Type.Literal('repository')])),reason:Type.String({minLength:1})},{additionalProperties:false}),
    async execute(_id,params,signal){return result(await request({action:'search',...params},signal));}});
  pi.registerTool({name:'shared_review_evidence',label:'查看共享证据与其他任务',
    description:'先检查其他任务负责范围和已保存的相关源码证据。按证据ID获取原文，避免重新读取和重复核查；其他任务结论仍须核对证据。',
    parameters:Type.Object({evidence_ids:Type.Optional(Type.Array(Type.String(),{maxItems:6}))},{additionalProperties:false}),
    async execute(_id,params,signal){return result(await request({action:'shared',...params},signal));}});
  pi.registerTool({name:'review_graph',label:'按任务查询固定索引',
    description:'沿所引用证据中观察到的具体符号查询所选代码图；已导入符号上的成员访问可作为定向查询依据。图结果只用于定位，须核实实际关系。先用已有证据；JSX/动态引用缺边时改用一次精确文本查询，不能反复探测图覆盖。',
    parameters:Type.Object({operation:Type.Union(['symbol','callers','callees','snippet'].map(v=>Type.Literal(v))),
      query:Type.String({minLength:3,maxLength:160}),evidence_id:Type.String(),reason:Type.String({minLength:1})},{additionalProperties:false}),
    reachesTools:()=>'all',
    prepareLoadout(loadout){return {hiddenDeclarations:loadout.declared
      .filter(t=>t.name==='codegraph_explore').map(t=>t.name)};},
    async execute(_id,params,signal,_update,ctx){
      if(process.env.MR_TASK_GRAPH_AVAILABLE!=='1')return {content:[{type:'text',text:'本次固定索引不可用；使用现有源码和精确引用检索，无法确认部分记为limited，不重复探测索引。'}],details:{unavailable:true},isError:true};
      const cbm=!!process.env.MR_CBM_PROJECT;
      const tool=cbm ? 'mcp__mr_cbm__'+({symbol:'search_graph',callers:'trace_path',callees:'trace_path',snippet:'get_code_snippet'}[params.operation]) : 'codegraph_explore';
      const args=cbm ? {project:process.env.MR_CBM_PROJECT,...(params.operation==='symbol'?{query:params.query,limit:12,max_output_tokens:1400}:
        params.operation==='snippet'?{qualified_name:params.query,max_lines:60,max_output_tokens:1800}:
        {function_name:params.query,direction:params.operation==='callers'?'inbound':'outbound',depth:2,limit:20,max_output_tokens:1600})}:
        {query:params.query,maxFiles:5,projectPath:process.env.MR_TASK_ROOT};
      const base={tool,args,evidence_id:params.evidence_id,reason:params.reason};
      const cached=await request({action:'graph_lookup',...base},signal);
      if(cached.cached)return {...result(cached.evidence),isError:!!cached.evidence.is_error};
      let evidence;
      try {
        evidence=await ctx.executeTool(tool,args,{signal});
      } catch (error) {
        if(signal?.aborted)throw error;
        // Thrown failures must close the shared in-flight query too. Otherwise
        // another task waits for a result that will never be stored.
        evidence={content:[{type:'text',text:'图查询执行失败：'+String(error?.message ?? error)}],isError:true};
      }
      const saved=await request({action:'graph_store',...base,result:evidence},signal);
      return {...result(saved),isError:!!saved.is_error};
    }});
  const schema=JSON.parse(readFileSync(process.env.MR_TASK_SCHEMA,'utf8'));
  const objectOrJsonString = description => Type.Union([Type.Object({}, {additionalProperties:true}), Type.String()], {description});
  const itemHelp = {finding:'候选对象：file、line、version、severity、title、what_changed、what_is_affected、evidence、expansion_trace、trigger、adverse_impact、change_origin、evidence_ids、clue_ids；不关联任何已有线索的新问题填空 clue_ids 并说明 new_issue_reason', clue_result:'线索结论对象：clue_id、status、conclusion、evidence_ids、unmet_conditions', risk:'风险对象：id、file、question、what_would_close_it、change_relation、change_basis、scope', question:'问题对象：id、question、files、status、evidence', limitation:'限制对象：text'};
  for (const [name, kind, label] of [
    ['record_finding','finding','保存一条候选'],
    ['record_clue_result','clue_result','保存一条线索结论'],
    ['record_risk','risk','保存一条未确认风险'],
    ['record_question','question','保存一个问题'],
    ['record_limitation','limitation','保存一条调查限制'],
  ]) pi.registerTool({name,label,
    description:'逐条保存当前任务的结果；key 用作幂等键。修订已有条目时提供上次回执的 previous_digest；字段错误只影响此条，原文会保留。',
    parameters:Type.Object({key:Type.String({minLength:1,maxLength:100}),item:objectOrJsonString(itemHelp[kind]+'；优先传对象，也接受完整 JSON 对象字符串。'),previous_digest:Type.Optional(Type.String())},{additionalProperties:false}),
    async execute(_id,params,signal){const data=await request({action:'record',kind,...params},signal);
      return {...result(data),isError:!data.accepted};}});
  pi.registerTool({name:'finish_recorded_exploration',label:'结束已逐条保存的任务',
    description:'基于已经保存的逐条结果提交任务结论，无需重复输出候选和线索。结束前先领取追加线索。',
    parameters:Type.Object({summary:Type.String(),resolution:objectOrJsonString('结论对象：status、conclusion、evidence_ids、unmet_conditions；优先传对象。')},{additionalProperties:false}),
    async execute(_id,params,signal){const data=await request({action:'finish_records',...params},signal);
      if(data.accepted){closed=true;clearTimeout(warning);timing('task_closed');return {...result(data),terminate:true};}
      return {...result(data),isError:true};}});
  pi.registerTool({name:'finish_exploration',label:'提交任务闭合结果',
    description:'证据足够、风险排除或无法继续时立即提交完整结果并结束会话。正常结论写resolution/closed questions；仅本次缺陷写findings。无需再生成报告。',
    parameters:schema,
    async execute(_id,report,signal){
      const data=await request({action:'finish',report},signal);
      if(data.accepted){closed=true;clearTimeout(warning);timing('task_closed');return {...result(data),terminate:true};}
      return {content:[{type:'text',text:JSON.stringify(data)}],details:data,isError:true};
    }});
  // Archive model-issued graph and source queries as delivered task evidence.
  pi.on('tool_result', async (event, ctx) => {
    if (event.parentToolCallId || !(event.toolName.startsWith('mcp__mr_cbm__') || ['read','bash','grep','find','ls'].includes(event.toolName))) return;
    try {
      const dir=process.env.MR_REVIEW_TOOL_ARCHIVE;
      let content=event.content || [], archive=null;
      const raw=JSON.stringify(content);
      if (Buffer.byteLength(raw,'utf8') > 100000) {
        if (!dir) throw new Error('大型结果未配置原文存档目录');
        mkdirSync(dir,{recursive:true,mode:0o700});
        archive=join(dir,'direct-'+randomUUID()+'.json');
        writeFileSync(archive,raw,{encoding:'utf8',mode:0o600,flag:'wx'});
        content=[{type:'text',text:'大型原始结果已存档，以下仅为前 20000 字符：\n'+raw.slice(0,20000)}];
      }
      const saved = await request({action:'direct_store',tool:event.toolName,args:event.input || {},
        result:{content,isError:!!event.isError,large_result_archive:archive}},ctx.signal);
      return {content:[{type:'text',text:JSON.stringify(saved)}]};
    } catch (error) {
      return {content:[...(event.content || []),{type:'text',text:'证据保存失败，不能作为已交付证据引用：'+String(error?.message || error)}],isError:true};
    }
  });
  pi.on('tool_call',event=>{
    if(closed)return {block:true,reason:'任务已闭合',terminate:true};
    if(!event.parentToolCallId && event.toolName==='codegraph_explore')
      return {block:true,reason:'CodeGraph 查询通过 review_graph 调用。'};
  });
}
