import { Type } from '@sinclair/typebox';
import { appendFile } from 'node:fs/promises';

export default function dispatchExploration(pi) {
  // Record timing only, never payloads, headers, credentials or reasoning text.
  const timing = (type, extra = {}) => process.env.MR_PLANNER_TIMING
    ? appendFile(process.env.MR_PLANNER_TIMING, JSON.stringify({type, at:Date.now(), ...extra})+'\n', {mode:0o600})
    : undefined;
  let stream = {events:0, toolDeltas:0, legacyFunctionDeltas:0, finishToolCalls:0};
  let enforced = false;
  pi.on('before_provider_request', async event => {
    stream = {events:0, toolDeltas:0, legacyFunctionDeltas:0, finishToolCalls:0};
    const payload = event.payload || {};
    const tools = Array.isArray(payload.tools) ? payload.tools : [];
    const isChat = Array.isArray(payload.messages) &&
      tools.some(tool => tool.type === 'function' && tool.function?.name === 'dispatch_exploration');
    const isResponses = Array.isArray(payload.input) &&
      tools.some(tool => tool.type === 'function' && tool.name === 'dispatch_exploration');
    const canEnforce = process.env.MR_DISPATCH_REQUIRED_ONCE === '1' && !enforced &&
      (isChat || isResponses);
    let next;
    if (canEnforce) {
      enforced = true;
      next = {...payload, tool_choice:isChat
        ? {type:'function',function:{name:'dispatch_exploration'}}
        : {type:'function',name:'dispatch_exploration'}};
    }
    await timing('request_start', {tools:tools.length, forcedDispatch:!!next,
      hasResponseFormat:!!(payload.response_format || payload.text?.format)});
    return next;
  });
  pi.on('after_provider_response', () => timing('response_headers'));
  // Record counts only, not provider payloads, text, arguments or credentials.
  pi.on('provider_stream_event', event => {
    stream.events++;
    const data = event.data || {};
    for (const choice of Array.isArray(data.choices) ? data.choices : []) {
      if (Array.isArray(choice.delta?.tool_calls)) stream.toolDeltas += choice.delta.tool_calls.length;
      if (choice.delta?.function_call) stream.legacyFunctionDeltas++;
      if (choice.finish_reason === 'tool_calls' || choice.finish_reason === 'function_call') stream.finishToolCalls++;
    }
    if (typeof data.type === 'string' && (data.type.startsWith('response.function_call_arguments.') ||
        (data.type === 'response.output_item.added' && data.item?.type === 'function_call'))) stream.toolDeltas++;
  });
  pi.on('turn_end', () => timing('turn_end', {providerStream:{...stream}}));
  pi.registerTool({
    name: 'read_review_diff',
    label: '读取固定 diff 页面',
    description: '仅读取本次固定 diff 的指定页；第 1 页已在初始输入提供。无法访问其他文件。',
    parameters: Type.Object({page:Type.Integer({minimum:1})}, {additionalProperties:false}),
    async execute(_id, params, signal) {
      const endpoint = new URL(process.env.MR_DISPATCH_ENDPOINT);
      endpoint.pathname = '/diff';
      const response = await fetch(endpoint, {method:'POST',signal,
        headers:{'content-type':'application/json','authorization':`Bearer ${process.env.MR_DISPATCH_TOKEN}`},
        body:JSON.stringify(params)});
      return {content:[{type:'text',text:await response.text()}],details:{success:response.ok}};
    },
  });
  pi.registerTool({
    name: 'dispatch_exploration',
    label: '派发探索任务',
    description: '发现需要跨出 MR diff 核查的具体线索时，立即提交一个探索任务；返回后继续审查 diff。',
    parameters: Type.Object({
      id: Type.String(), direction_id: Type.String(), change_file: Type.String(), parent_task_id:Type.Optional(Type.String()),
      change_location: Type.String(), change_fact: Type.String(), potential_impact: Type.String(),
      question: Type.String(), evidence: Type.String(), scope:Type.String(), stop_condition: Type.String(),
      clues: Type.Array(Type.Object({id:Type.String(), known_fact:Type.String(), hypothesis:Type.String(),
        question:Type.String(), potential_impact:Type.String(), stop_condition:Type.String()}, {additionalProperties:false}),{minItems:1}),
      diff_refs: Type.Array(Type.Object({file:Type.String(),page:Type.Integer({minimum:1})},{additionalProperties:false}),{minItems:1,maxItems:8}),
    }, { additionalProperties: false }),
    async execute(_id, task, signal) {
      try {
        const response = await fetch(process.env.MR_DISPATCH_ENDPOINT, {
          method: 'POST', signal, headers: {'content-type':'application/json', 'authorization': `Bearer ${process.env.MR_DISPATCH_TOKEN}`},
          body: JSON.stringify(task),
        });
        const result = await response.text();
        if (response.ok) await timing('dispatch_accepted');
        return { content: [{type:'text', text: result}], details: {accepted: response.ok} };
      } catch (error) {
        if (process.env.MR_DISPATCH_FAILURES) {
          await appendFile(process.env.MR_DISPATCH_FAILURES, JSON.stringify({id:task.id, direction_id:task.direction_id,
            question:task.question, error:'派发请求未到达运行器或未收到响应', at:Date.now()/1000})+'\n', {mode:0o600});
        }
        return {content: [{type:'text', text: `任务提交失败：${String(error)}；请记录未完成范围。`}], details:{accepted:false}};
      }
    },
  });
  pi.registerTool({
    name:'append_exploration_clues', label:'追加影响链线索',
    description:'发现已派发任务的同一影响链新线索时追加；若任务已关闭，另派关联补充任务。',
    parameters:Type.Object({task_id:Type.String(), clues:Type.Array(Type.Object({id:Type.String(), known_fact:Type.String(), hypothesis:Type.String(), question:Type.String(), potential_impact:Type.String(), stop_condition:Type.String()}, {additionalProperties:false}),{minItems:1}), diff_refs:Type.Array(Type.Object({file:Type.String(),page:Type.Integer({minimum:1})},{additionalProperties:false}),{minItems:1,maxItems:8})},{additionalProperties:false}),
    async execute(_id, params, signal) {
      const endpoint=new URL(process.env.MR_DISPATCH_ENDPOINT); endpoint.pathname='/append';
      try {const response=await fetch(endpoint,{method:'POST',signal,headers:{'content-type':'application/json','authorization':`Bearer ${process.env.MR_DISPATCH_TOKEN}`},body:JSON.stringify(params)});
        return {content:[{type:'text',text:await response.text()}],details:{accepted:response.ok}};
      } catch(error){return {content:[{type:'text',text:`追加失败：${String(error)}`}],details:{accepted:false}};}
    },
  });

}
