"""测试专用历史快照夹具：模拟旧版本落盘，绝不通过新保存接口写入模型明细。"""
import copy
from uuid import uuid4

from dybot.superpowers.engine import qa_store, qa_workbook
from dybot.superpowers.engine.qa_templates import load_template
from dybot.superpowers.engine.storage import atomic_write


def install_legacy_snapshot(root, answers, *, module='expense', scope='甲院/一期'):
    root = qa_store._workspace(root)
    template = load_template(module)
    sid = qa_store._digest(scope.encode())[:16]
    version = uuid4().hex
    records = []
    for answer in copy.deepcopy(answers):
        answer.pop('expected_revision', None)
        answer.setdefault('attachments', [])
        answer.update(confirmed_by='历史确认人', confirmed_at='2026-01-01T00:00:00+00:00',
                      revision=qa_store._digest(qa_store._json(answer).encode()))
        records.append(answer)
    memory = dict(module=module, template_revision=template['revision'], scope=scope, scope_id=sid,
                  answer_version=version, version_number=1, records=records, batches={})
    directory = qa_store._scope_dir(root, module, sid, template['revision'])
    version_dir = directory / 'versions' / version
    version_dir.mkdir(parents=True)
    metadata = qa_store._metadata(root, template, sid, version, 'version-' + version, 1)
    baseline = qa_workbook.build_workbook(version_dir / 'answers.xlsx', template, records, metadata)
    atomic_write(version_dir / 'memory.json', qa_store._json(memory))
    atomic_write(version_dir / 'memory.md', qa_store._markdown(memory))
    manifest = dict(metadata=metadata, baseline=baseline, scope=scope,
                    revisions={record['question_id']: record['revision'] for record in records},
                    completeness={record['question_id']: record['research_complete'] for record in records},
                    hashes={name: qa_store._file_digest(version_dir / name)
                            for name in ('memory.json', 'memory.md', 'answers.xlsx')})
    atomic_write(version_dir / 'manifest.json', qa_store._json(qa_store._envelope(manifest)))
    atomic_write(directory / 'current.json', qa_store._json(dict(answer_version=version,
                 manifest_sha256=qa_store._file_digest(version_dir / 'manifest.json'))))
    return qa_store.read_qa(root, module, sid)
