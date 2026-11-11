import importlib.util, pathlib, subprocess, tempfile, unittest
spec = importlib.util.spec_from_file_location('review', pathlib.Path(__file__).resolve().parents[1]/'review.py')
r=importlib.util.module_from_spec(spec);spec.loader.exec_module(r)
class BaselinesTest(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.repo=pathlib.Path(self.tmp.name)
  self.git('init','-q');self.git('config','user.name','PoC test');self.git('config','user.email','test@example.test')
  self.write('shared.txt','old\n');self.git('add','.');self.git('commit','-qm','common');self.common=self.git('rev-parse','HEAD')
  self.git('switch','-qc','target');self.write('target-only.txt','target\n');self.git('add','.');self.git('commit','-qm','target');self.target=self.git('rev-parse','HEAD')
  self.git('switch','-qc','source',self.common);self.write('source-only.txt','source\n');self.git('add','.');self.git('commit','-qm','source');self.head=self.git('rev-parse','HEAD')
 def tearDown(self):self.tmp.cleanup()
 def git(self,*args):return subprocess.run(['git','-C',str(self.repo),*args],capture_output=True,text=True,check=True).stdout.strip()
 def write(self,name,text):(self.repo/name).write_text(text)
 def test_diverged_branches(self):
  b=r.resolve_baselines(self.repo,self.target,self.head)
  self.assertEqual(b['diff_base_sha'],self.common);self.assertEqual(b['merge_status'],'clean')
  self.assertEqual(self.git('diff','--name-only',b['diff_base_sha'],self.head),'source-only.txt')
  self.assertEqual(self.git('diff','--name-only',self.target,b['merge_tree_sha']),'source-only.txt')
  self.assertIn('target-only.txt',self.git('diff','--name-only',self.target,self.head))
  prompt=r.comparison_prompt(b);self.assertIn(f'git diff {self.common} {self.head}',prompt);self.assertIn(f'git diff {self.target} {b["merge_tree_sha"]}',prompt)
 def test_explicit_baseline(self):
  b=r.resolve_baselines(self.repo,self.target,self.head,self.common);self.assertEqual(b['diff_base_source'],'user_supplied_gitlab_diff_base_unverified')
  with self.assertRaises(ValueError):r.resolve_baselines(self.repo,self.target,self.head,self.target)
 def test_conflict(self):
  self.write('shared.txt','source\n');self.git('commit','-qam','source conflict');head=self.git('rev-parse','HEAD')
  self.git('switch','-q','target');self.write('shared.txt','target\n');self.git('commit','-qam','target conflict');target=self.git('rev-parse','HEAD')
  b=r.resolve_baselines(self.repo,target,head);self.assertEqual(b['merge_status'],'conflicted');self.assertIsNone(b['merge_tree_sha']);self.assertIn('冲突',r.comparison_prompt(b))
if __name__=='__main__':unittest.main()
