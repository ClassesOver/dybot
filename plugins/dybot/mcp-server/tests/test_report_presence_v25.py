"""无答案存在性取证必须绑定本轮真实准备记录。"""
from datetime import datetime, timezone
from copy import deepcopy
import pytest
from dybot.superpowers.engine import report_appendices
from dybot.superpowers.engine.trace import TraceStore
from test_report_appendices import configuration


@pytest.mark.parametrize('damage',[None,'missing','stale','failed','pages'])
def test_unanswered_presence_requires_current_preparation(tmp_path,monkeypatch,damage):
    original=TraceStore.__init__
    monkeypatch.setattr(TraceStore,'__init__',lambda self,workspace,*args,**kwargs:original(self,workspace,root=tmp_path/'trace'))
    report,state,q,_=configuration(tmp_path,monkeypatch,[{'id':1,'name':'配置'}])
    source=report.pop('configuration_attachments')[0]
    qid=q['question_id']
    answer=next(a for a in state['records'] if a['question_id']==qid)
    state['records'].remove(answer)
    record=next(r for r in report['records'] if r['question_id']==qid)
    record['answer_revision']=None
    ref=source['pages'][0]['evidence_ref']
    store=TraceStore(tmp_path)
    events=store.read(ref['trace_id'])
    query=next(e for e in events if e.get('event')=='odoo.read')
    prepare_context=deepcopy(report['basis'])
    if damage=='stale': prepare_context['answer_version']='stale'
    store.append('new-presence',dict(event='inspection.prepare',tool='dy_inspection_prepare',status='ok',span_id='prepare-v25',trace_context=prepare_context))
    store.append('new-presence',dict(event='tool.end',tool='dy_inspection_prepare',status='error' if damage=='failed' else 'ok',span_id='prepare-v25'))
    report['preparation_ref']=dict(trace_id='new-presence',span_id='prepare-v25')
    if damage=='missing': report.pop('preparation_ref')
    query.pop('timestamp',None);query.pop('workspace_id',None)
    import json
    query['domain']=json.loads(query['domain'])
    query['trace_context']['answer_revision']=None
    store.append('new-presence',query)
    store.append('new-presence',dict(event='tool.end',tool='dy_odoo_record_search_read',status='ok',span_id=ref['span_id']))
    ref['trace_id']='new-presence'
    record['verified_at']=datetime.now(timezone.utc).isoformat()
    report['configuration_evidence']=[dict(question_id=qid,pages=[] if damage=='pages' else source['pages'],
        query_review=source['query_review'])]
    result=report_appendices._query_presence(tmp_path,report,state)[qid][0]
    assert result['status']==('存在' if damage is None else '未知'), result
