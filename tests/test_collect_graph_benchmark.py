import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from collect_graph_benchmark import collect, query_symbol


class CollectorTests(unittest.TestCase):
    def test_codegraph_limit_expands_until_not_truncated(self):
        replies=[{'truncated':True,'definitions':[]},{'truncated':False,'definitions':[]}]
        with tempfile.TemporaryDirectory() as tmp, patch('collect_graph_benchmark.run') as run:
            run.side_effect=[{'exit_code':0,'stdout':json.dumps(item)} for item in replies]
            result=query_symbol('codegraph','Symbol',Path(tmp),{},10,Path(tmp))
            self.assertEqual(result['pagination'],'complete')
            self.assertEqual(len(result['artifacts']),2)
            self.assertIn('20',run.call_args_list[1].args[0])

    def test_repeated_cursor_is_incomplete_and_stops(self):
        reply={'callers':{'groups':[{'rows':[['caller',1]]}]},'has_more':True,'next_cursor':'same'}
        with tempfile.TemporaryDirectory() as tmp, patch('collect_graph_benchmark.run') as run:
            run.return_value={'exit_code':0,'stdout':json.dumps(reply)}
            result=query_symbol('codebase_memory','Symbol',Path(tmp),{},10,Path(tmp))
            self.assertEqual(result['pagination'],'invalid_cursor')
            self.assertEqual(run.call_count,2)

    def test_collects_from_isolated_fixed_clone_without_modifying_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);repo=root/'source';repo.mkdir()
            def git(*args):return subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True,text=True).stdout.strip()
            git('init','-q');git('config','user.name','Test');git('config','user.email','test@example.test')
            (repo/'source.ts').write_text('export const value = 1;\n')
            git('add','.');git('commit','-qm','fixture');head=git('rev-parse','HEAD')
            fake=root/'fake-graph';fake.write_text('''#!/bin/sh
printf '{"initialized":true,"project":"benchmark","status":"ready","index":{"state":"complete","pendingRefs":0},"root_path":"%s","projectPath":"%s"}\\n' "$(pwd -P)" "$(pwd -P)"
''');fake.chmod(0o755)
            out=root/'results'
            with patch('collect_graph_benchmark.CODEGRAPH',fake),patch('collect_graph_benchmark.CBM',fake):
                result=collect(repo,{'head':head,'symbols':['sampleSymbol']},out,timeout=10)
            self.assertTrue(result['snapshot_verified_after'])
            self.assertEqual(len(result['backends']['codegraph']['queries']),1)
            self.assertEqual(len(result['backends']['codebase_memory']['queries']),1)
            self.assertEqual(git('status','--porcelain'),'')
            self.assertEqual(json.loads((out/'codegraph/sampleSymbol.json').read_text())['exit_code'],0)
            with self.assertRaises(FileExistsError):collect(repo,{'head':head,'symbols':['sampleSymbol']},out,timeout=10)
