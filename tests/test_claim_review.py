import pathlib,sys,unittest
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
import claim_review as c


def verdict():
    return {'claim_schema':'1','classification':'confirmed','change_origin':'introduced','validation_scope':'static',
            'citations':[{'version':'head','file':'a.ts','line':1,'quote':'x'}],
            'claims':[{'role':role,'statement':role+' statement','status':'supported','reason':'reason',
                       'evidence':[{'citation_index':0,'relation':'supports','explanation':'link to claim'}]} for role in c.ROLES]}

class ClaimAssessmentTest(unittest.TestCase):
 def test_open_causal_chain_cannot_be_confirmed(self):
  v=verdict();v['claims'][2]['status']='unresolved';v['claims'][2]['evidence']=[]
  self.assertEqual(c.assess_claims(v)['classification'],'needs_validation')
 def test_static_complete_and_prior_origin(self):
  v=verdict();self.assertEqual(c.assess_claims(v)['classification'],'confirmed')
  v.update(classification='preexisting',change_origin='preexisting');self.assertEqual(c.assess_claims(v)['classification'],'preexisting')
 def test_refutation_must_be_explicit_and_fully_scoped(self):
  v=verdict();v['classification']='rejected';v['claims'][2]['status']='refuted';v['claims'][2]['evidence'][0]['relation']='refutes'
  self.assertEqual(c.assess_claims(v)['classification'],'rejected')
  v['claims'][3]['status']='unresolved';v['claims'][3]['evidence']=[];self.assertEqual(c.assess_claims(v)['classification'],'needs_validation')
 def test_runtime_or_model_uncertainty_prevents_promotion(self):
  v=verdict();v['validation_scope']='runtime_required';self.assertEqual(c.assess_claims(v)['classification'],'needs_validation')
  v['validation_scope']='static';v['classification']='needs_validation';self.assertEqual(c.assess_claims(v)['classification'],'needs_validation')
 def test_decisions_require_linked_relevant_evidence(self):
  v=verdict();v['claims'][0]['evidence'][0]['citation_index']=4;self.assertTrue(c.assess_claims(v)['errors'])
  v=verdict();v['claims'][0]['evidence'][0]['relation']='refutes';self.assertTrue(c.assess_claims(v)['errors'])
  v=verdict();v['claims'][0]['status']=[];self.assertTrue(c.assess_claims(v)['errors'])
  v=verdict();v['claims'].pop();self.assertTrue(c.assess_claims(v)['errors'])
  self.assertEqual(c.assess_claims({'classification':'confirmed'})['classification'],'needs_validation')
if __name__=='__main__': unittest.main()
