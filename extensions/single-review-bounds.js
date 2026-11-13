// Restrict the supplied path of each read/search tool to the snapshot worktree.
// This is a path guard, not an OS sandbox; tools may follow filesystem links.
import fs from 'node:fs';
import path from 'node:path';

export function validatePath(root, requested) {
  if (requested !== undefined && (typeof requested !== 'string' || !requested.trim())) return false;
  try {
    const base=fs.realpathSync(root);
    const target=fs.realpathSync(path.resolve(base, requested || '.'));
    const rel=path.relative(base,target);
    return rel==='' || (!path.isAbsolute(rel) && rel!=='..' && !rel.startsWith('..'+path.sep));
  } catch { return false; }
}
export default function singleReviewBounds(pi) {
  pi.on('tool_call', event => {
    if (event.toolName === 'codegraph_explore') {
      const root=process.env.MR_REVIEW_HEAD_WORKTREE, requested=event.input?.projectPath;
      let matches=false;
      try {
        matches=(requested === undefined || (typeof requested === 'string' && !!requested.trim())) &&
          fs.realpathSync(path.resolve(root, requested || '.')) === fs.realpathSync(root);
      } catch { /* Reject invalid or nonexistent paths. */ }
      if (!matches) return {block:true,reason:'图查询必须使用固定 HEAD 工作树根目录。'};
      return;
    }
    if (event.toolName.startsWith('mcp__mr_cbm__')) {
      if (!process.env.MR_CBM_PROJECT || event.input?.project !== process.env.MR_CBM_PROJECT) return {block:true,reason:'图查询必须使用本次固定快照索引。'};
      return;
    }
    if (!['read','grep','find','ls'].includes(event.toolName)) return {block:true,reason:'单 Agent 仅允许读取或搜索固定快照。'};
    if (!validatePath(process.env.MR_REVIEW_HEAD_WORKTREE, event.input?.path))
      return {block:true,reason:'路径必须指向固定 HEAD 工作树内存在的文件或目录。'};
  });
}
