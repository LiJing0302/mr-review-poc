// Shadow-only observation: provider retries may bypass these hooks.
import {appendFileSync} from 'node:fs';
export default function budgetObserver(pi) {
  const endpoint=process.env.MR_BUDGET_ENDPOINT;
  if (!endpoint) return;
  const agent=process.env.MR_BUDGET_AGENT;
  const token=process.env.MR_BUDGET_TOKEN;
  async function record(event, size=0) {
    try {
      const response=await fetch(endpoint,{method:'POST',headers:{'content-type':'application/json',authorization:`Bearer ${token}`},
        body:JSON.stringify({agent,event,size,phase:process.env.MR_BUDGET_PHASE || 'review'}),signal:AbortSignal.timeout(2000)});
      if (!response.ok) throw new Error('telemetry rejected');
    } catch (_) {
      // Do not log payloads, credentials, endpoint or error text.
      try { if (process.env.MR_BUDGET_FAILURE_LOG) appendFileSync(process.env.MR_BUDGET_FAILURE_LOG,event+'\n'); } catch (_) {}
    }
  }
  pi.on('before_provider_request', async () => { await record('model_request'); });
  pi.on('tool_call', async event => { if (!event.parentToolCallId) await record('tool_call'); });
  pi.on('tool_execution_end', async event => {
    if (!event.parentToolCallId) await record('tool_output',Buffer.byteLength(JSON.stringify(event.result || {}),'utf8'));
  });
}
