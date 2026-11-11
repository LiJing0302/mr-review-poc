#!/usr/bin/env python3
"""Validate structured model assessments and derive conservative review categories.

This validates structure and evidence links, not the truth of a model's semantic judgment.
"""
ROLES = ('change', 'trigger', 'relationship', 'impact', 'origin')
STATES = ('supported', 'refuted', 'unresolved')
POLICY_VERSION = 'conservative-claims-2'
# Decision table: unresolved/runtime -> pending; closed causal refutation -> rejected;
# all supported + introduced/exacerbated -> confirmed; all supported + prior -> preexisting.
# Refuting the change description alone does not disprove the alleged business failure.


def assess_claims(verdict):
    errors=[]
    if not isinstance(verdict,dict) or verdict.get('claim_schema') != '1':
        return {'errors':['missing structured claim assessment; legacy verdict requires re-verification'], 'classification':'needs_validation', 'claims':[]}
    claims=verdict.get('claims')
    citations=verdict.get('citations')
    if not isinstance(claims,list) or len(claims)!=len(ROLES) or any(not isinstance(c,dict) for c in claims):
        return {'errors':['exactly one assessment for each required claim role is required'],'classification':'needs_validation','claims':[]}
    roles=[c.get('role') for c in claims]
    if any(not isinstance(role,str) for role in roles) or sorted(roles)!=sorted(ROLES):
        errors.append('claim roles must occur exactly once')
    citation_count=len(citations) if isinstance(citations,list) else 0
    for c in claims:
        role=c.get('role'); state=c.get('status'); links=c.get('evidence')
        if state not in STATES: errors.append(f'{role}: invalid claim status')
        if not isinstance(c.get('statement'),str) or not c['statement'].strip(): errors.append(f'{role}: missing claim statement')
        if not isinstance(c.get('reason'),str) or not c['reason'].strip(): errors.append(f'{role}: missing assessment reason')
        if not isinstance(links,list): errors.append(f'{role}: evidence must be an array');continue
        if state in ('supported','refuted') and not links: errors.append(f'{role}: decided claim requires evidence')
        required_relation={'supported':'supports','refuted':'refutes'}.get(state) if isinstance(state,str) else None
        if required_relation and not any(isinstance(link,dict) and link.get('relation')==required_relation for link in links):
            errors.append(f'{role}: evidence must include {required_relation}')
        for link in links:
            if not isinstance(link,dict): errors.append(f'{role}: invalid evidence link');continue
            index=link.get('citation_index'); relation=link.get('relation'); explanation=link.get('explanation')
            if isinstance(index,bool) or not isinstance(index,int) or not 0<=index<citation_count: errors.append(f'{role}: invalid citation index')
            if relation not in ('supports','refutes'): errors.append(f'{role}: invalid evidence relation')
            if not isinstance(explanation,str) or not explanation.strip(): errors.append(f'{role}: missing evidence explanation')
    scope=verdict.get('validation_scope')
    if scope not in ('static','runtime_required','unknown'): errors.append('invalid validation scope')
    if errors:return {'errors':errors,'classification':'needs_validation','claims':claims}
    states={c['role']:c['status'] for c in claims}
    proposed=verdict.get('classification'); origin=verdict.get('change_origin')
    classification='needs_validation'
    if 'unresolved' not in states.values():
        if any(states[r]=='refuted' for r in ('trigger','relationship','impact')) and proposed=='rejected' and scope=='static':
            classification='rejected'
        elif all(s=='supported' for s in states.values()) and scope=='static':
            if origin in ('introduced','exacerbated') and proposed=='confirmed': classification='confirmed'
            elif origin=='preexisting' and proposed=='preexisting': classification='preexisting'
    return {'errors':[],'classification':classification,'claims':claims}
