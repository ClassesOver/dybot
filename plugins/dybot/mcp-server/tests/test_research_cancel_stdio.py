"""官方 MCP 客户端真实 stdio 取消通知能终止等待发布的工作线程。"""
import asyncio
import json

from mcp import ClientSession
from mcp.client.stdio import stdio_client

from dybot.superpowers.engine import qa_store
from dybot.superpowers.engine.qa_templates import load_template
from test_research_stdio_expanded import _parameters


def test_stdio_peer_cancel_reaches_save_worker(tmp_path):
    workspace = tmp_path / 'project'
    workspace.mkdir()
    template = load_template('expense')

    async def exercise():
        async with stdio_client(_parameters(workspace, tmp_path / 'codex')) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                async def status():
                    response = await session.call_tool('dy_research_save_control', dict(
                        trace_id='stdio-cancel-state', module='expense', batch_id='stdio-cancel', action='status'))
                    return json.loads(response.content[0].text)
                with qa_store.publication_lock(workspace, 'expense'):
                    task = asyncio.create_task(session.call_tool('dy_research_answers_save', dict(
                        trace_id='stdio-cancel', module='expense', batch_id='stdio-cancel', scope='当前项目',
                        template_revision=template['revision'], confirmed=True,
                        answers=[dict(question_id=template['questions'][0]['question_id'], answer='局部回答',
                                      research_complete=False, expected_revision=None)])))
                    try:
                        async with asyncio.timeout(10):
                            while (await status())['status'] == 'unknown':
                                await asyncio.sleep(.025)
                        task.cancel()
                        try:
                            await task
                        except asyncio.CancelledError:
                            pass
                        async with asyncio.timeout(5):
                            while (await status())['status'] != 'cancelled':
                                await asyncio.sleep(.025)
                    finally:
                        task.cancel()
                assert qa_store.read_qa(workspace, 'expense')['records'] == []
    asyncio.run(asyncio.wait_for(exercise(), 25))
