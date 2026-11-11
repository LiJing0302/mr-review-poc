// Register only read-only graph tools for this run's fixed worktree.
export default function codebaseMemory(pi) {
  const project=process.env.MR_CBM_PROJECT;
  const root=process.env.MR_CBM_ROOT;
  const binary=process.env.MR_CBM_BINARY;
  if (!project || !root || !binary) throw new Error('Codebase Memory snapshot configuration missing');
  const names=['search_graph','trace_path','query_graph','get_graph_schema','get_architecture','get_code_snippet','get_file_outline','search_code','check_index_coverage','index_status','detect_changes'];
  pi.registerMcpServer('mr_cbm', {command:binary,cwd:root,env:{CBM_CACHE_DIR:process.env.MR_CBM_CACHE,CBM_ALLOWED_ROOT:root},exposure:'hidden',toolExposure:Object.fromEntries(names.map(name=>[name,'direct']))});
  pi.on('tool_call', event => {
    if (event.toolName.startsWith('mcp__mr_cbm__') && event.input.project !== project) {
      return {block:true,reason:`只能查询本阶段固定索引 ${project}，请明确传入该 project。`};
    }
  });
}
