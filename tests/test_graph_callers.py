"""Exercise the installed Codebase Memory graph against known direct references."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import codebase_memory


@unittest.skipUnless(codebase_memory.BINARY.is_file(), 'Codebase Memory binary unavailable')
class CodebaseMemoryCallersTest(unittest.TestCase):
    def test_function_and_jsx_direct_caller(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)/'repo';root.mkdir()
            cache=Path(directory)/'cache';cache.mkdir()
            (root/'example.tsx').write_text(
                'export function computeTotal(x: number) { return x + 1; }\n'
                'export function caller() { return computeTotal(1); }\n'
                'export function Widget() { return <div>ok</div>; }\n'
                'export function Screen() { return <Widget />; }\n')
            env={**os.environ,'CBM_CACHE_DIR':str(cache),'CBM_ALLOWED_ROOT':str(root)}
            def invoke(*args):
                result=subprocess.run([str(codebase_memory.BINARY),'cli',*args],
                    env=env,capture_output=True,text=True,timeout=45,check=True)
                return json.loads(result.stdout)
            index=invoke('index_repository','--repo-path',str(root),'--name','fixture','--mode','fast')
            self.assertEqual(index['status'],'indexed')
            for symbol,caller in (('computeTotal','caller'),('Widget','Screen')):
                result=invoke('trace_path','--project','fixture','--function-name',symbol,
                              '--direction','inbound','--depth','1','--format','json')
                self.assertIn(caller,json.dumps(result,ensure_ascii=False))
