import copy
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import agent_catalog as catalog


class AgentDocumentTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=pathlib.Path(self.tmp.name)
        self.repo=self.root/'repo';self.repo.mkdir()
        self.other=self.root/'other';self.other.mkdir()
        for repo in (self.repo,self.other):
            subprocess.run(['git','init','-q',str(repo)],check=True)
        self.patch=mock.patch.object(catalog,'CATALOG',self.root/'agents.json');self.patch.start()

    def tearDown(self):
        self.patch.stop();self.tmp.cleanup()

    def test_repository_override_is_snapshot_and_shared_by_projection(self):
        default=catalog.default_documents([])['runtime_build']
        edited=default.replace('仅因新增或升级依赖', '仓库规则：仅因新增或升级依赖')
        catalog.save_repo(str(self.repo),[],documents={'runtime_build':edited})
        before=catalog.snapshot(str(self.repo))
        doc=before['agent_documents']['runtime_build']
        self.assertIn('仓库规则',doc['markdown'])
        self.assertIn('仓库规则',doc['dispatch']['do_not_dispatch'])
        self.assertNotIn('仓库规则',catalog.snapshot(str(self.other))['agent_documents']['runtime_build']['markdown'])
        catalog.save_repo(str(self.repo),[],documents={})
        self.assertIn('仓库规则',doc['markdown'])
        self.assertNotEqual(doc['digest'],catalog.snapshot(str(self.repo))['agent_documents']['runtime_build']['digest'])
        catalog.validate_document_snapshot(before['agent_documents'],before['directions'])
        broken=copy.deepcopy(before['agent_documents']);broken['runtime_build']['dispatch']['do_not_dispatch']='伪造'
        with self.assertRaises(ValueError):catalog.validate_document_snapshot(broken,before['directions'])

    def test_custom_and_disabled_directions_and_validation(self):
        custom={'id':'domain','name':'领域','responsibility':'领域技术问题','signals':'特定变更','enabled':True}
        catalog.save_repo(str(self.repo),[custom],disabled_builtins=['runtime_build'])
        snap=catalog.snapshot(str(self.repo))
        self.assertNotIn('runtime_build',snap['agent_documents'])
        self.assertIn('domain',snap['agent_documents'])
        self.assertIn('特定变更',snap['agent_documents']['domain']['dispatch']['dispatch_when'])
        catalog.validate_document_snapshot(snap['agent_documents'],snap['directions'])
        with self.assertRaises(ValueError):catalog.save_repo(str(self.repo),[custom],documents={'domain':'# 没有章节'})
        self.assertNotIn('runtime_build',catalog.snapshot(str(self.repo))['agent_documents'])

if __name__=='__main__':unittest.main()
