"""显式处置迁移候选通过既有草稿 MCP 入口传递。"""
from unittest.mock import Mock
import server
from dybot.superpowers.engine import qa_drafts


def test_draft_mcp_accepts_exact_source_candidate_resolution(tmp_path, monkeypatch):
    action = Mock(return_value={'status': 'saved'})
    monkeypatch.setattr(qa_drafts, 'draft_action', action)
    candidates = [{'source_revision': 'a' * 64, 'source_question_id': 'OLD-EMPLOYEE'}]
    result, error = server.execute_engine_tool('dy_research_draft', dict(
        trace_id='resolve-candidate', module='expense', action='save',
        draft_id='test', expected_revision='current', resolved_migration_candidates=candidates), tmp_path)
    assert error is None, error
    assert result['status'] == 'saved'
    assert action.call_args.kwargs['resolved_migration_candidates'] == candidates
