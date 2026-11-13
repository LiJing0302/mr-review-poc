import json
from pathlib import Path
import unittest
from graph_benchmark import assess


class GraphBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.reference=json.loads((Path(__file__).parent/'fixtures/mr_5174_graph_relations.json').read_text())

    def backend(self):
        return {'index_head':self.reference['head'],'pages_complete':True,'relations':[
            {'id':item['id'],'status':'undetermined','basis':'需要人工复核',
             'query':'trace symbol','raw_artifact':'query-result.json','reviewer':'reviewer'}
            for item in self.reference['cases']]}

    def test_incomplete_is_not_silently_counted_as_success(self):
        cbm=self.backend();cbm['relations'].pop();cbm['pages_complete']=False
        result=assess(self.reference,{'head':self.reference['head'],'backends':
                                      {'codegraph':self.backend(),'codebase_memory':cbm}})
        self.assertFalse(result['complete'])
        self.assertEqual(result['backends']['codebase_memory']['unassessed'],['dynamic_ref'])

    def test_manual_labels_require_trace_and_exact_snapshot(self):
        cbm=self.backend();cbm['index_head']='wrong';cbm['relations'][0]['raw_artifact']=''
        result=assess(self.reference,{'head':self.reference['head'],'backends':
                                      {'codegraph':self.backend(),'codebase_memory':cbm}})
        self.assertFalse(result['complete'])
        self.assertIn('hook_call',result['backends']['codebase_memory']['unassessed'])
        self.assertTrue(any('snapshot' in e for e in result['errors']))

    def test_complete_records_explicit_human_uncertainty(self):
        result=assess(self.reference,{'head':self.reference['head'],'backends':
                                      {'codegraph':self.backend(),'codebase_memory':self.backend()}})
        self.assertTrue(result['complete'])
        self.assertEqual(result['backends']['codegraph']['counts']['undetermined'],len(self.reference['cases']))
