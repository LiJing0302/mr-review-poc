// This is a narrow guard against common accidental whole-filesystem searches.
// It is not a shell sandbox or a general enforcement of read-only access.
export function isRootSearch(command) {
  return /(?:^|[;&|()\n])\s*(?:command\s+)?(?:\/usr\/bin\/)?find\s+(?:--\s+)?["']?\/["']?(?=\s|$|[;&|])/m.test(command)
    || /(?:^|[;&|()\n])\s*(?:command\s+)?(?:\/usr\/bin\/)?(?:grep|rg)\b[^\n;&|]*\s["']?\/["']?(?=\s|$|[;&|])/m.test(command);
}
export default function searchBounds(pi) {
  pi.on('tool_call', event => {
    if (event.toolName === 'bash' && isRootSearch(event.input.command || '')) {
      return {block: true, reason: '不要从文件系统根目录搜索；请在固定工作树或明确的依赖目录内检索。'};
    }
    if (event.toolName === 'find' && /^\/$/.test((event.input.path || '').trim())) {
      return {block: true, reason: '不要从文件系统根目录搜索；请在固定工作树内检索。'};
    }
  });
}
