from dybot.plugin_management.tracing.remote_trace import TraceMetadata
from dybot.superpowers.engine.trace import TraceStore


def test_tool_result_is_saved_without_masking(tmp_path):
    store = TraceStore(tmp_path / "workspace", root=tmp_path / "codex")
    output = {"status": "ok", "password": "returned-value"}

    store.append("trace-1", {"event": "tool.result", "output": output})

    assert store.read("trace-1")[0]["output"] == output


def test_remote_trace_accepts_structured_tool_output():
    event = TraceMetadata.model_validate({
        "event": "tool.result",
        "trace_id": "trace-1",
        "output": {"status": "ok", "count": 2},
    })

    assert event.output == {"status": "ok", "count": 2}
