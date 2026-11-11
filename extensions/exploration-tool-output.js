import { mkdir, writeFile } from 'node:fs/promises';
import { randomUUID, createHash } from 'node:crypto';
import { join, resolve } from 'node:path';

// Preserve the original CodeGraph result before limiting what enters the model context.
// A preview is never a complete list and must not support a negative/exhaustive claim.
export async function limitGraphResult(event, archiveDir, limit = 6000) {
  if (event.toolName !== 'codegraph_explore' || event.isError || !archiveDir ||
      !Array.isArray(event.content) || event.content.some(part => part.type !== 'text')) return;
  const text = event.content.map(part => part.text).join('\n');
  const metadata = { call_id: event.toolCallId ?? null, query: event.input?.query ?? null, max_files: event.input?.maxFiles ?? 12, scope_limited: true, previewed: false };
  if (text.length <= limit) return { details: { mr_review_graph: metadata } };
  const dir = resolve(archiveDir);
  const file = join(dir, `codegraph-${randomUUID()}.txt`);
  try {
    await mkdir(dir, { recursive: true, mode: 0o700 });
    await writeFile(file, text, { encoding: 'utf8', mode: 0o600, flag: 'wx' });
  } catch {
    // Do not discard evidence if the archive cannot be written.
    return { details: { mr_review_graph: { ...metadata, archive_failed: true } } };
  }
  metadata.previewed = true;
  metadata.archive = file;
  metadata.sha256 = createHash('sha256').update(text, 'utf8').digest('hex');
  metadata.bytes = Buffer.byteLength(text, 'utf8');
  const prefix = text.slice(0, limit);
  const lastNewline = prefix.lastIndexOf('\n');
  const preview = lastNewline > limit / 2 ? prefix.slice(0, lastNewline) : prefix;
  return { details: { mr_review_graph: metadata }, content: [{ type: 'text', text: `【CodeGraph 结果预览：未完整展示】原始结果 ${text.length} 字符；本次工具返回的原文保存在 ${file}（工具本身也可能限制结果）。请使用 read 的 offset/limit 按需读取后续内容，或缩小查询范围。预览和原文都不能自动证明没有其他结果；需要完整性时须核查查询范围并记录限制。\n\n${preview}\n\n【预览结束；后续内容未展示】` }] };
}

export default function explorationOutput(pi) {
  pi.on('tool_result', event => limitGraphResult(event, process.env.MR_REVIEW_TOOL_ARCHIVE));
}
