"""Receipt repair needs a unique result for every other member of this batch."""

from cubeloop.providers.base import ToolResultMessage
from cubeloop.providers.faux import faux_assistant_message, faux_tool_call

from cubeplex.services.tool_job_recovery import missing_calls


def test_only_repair_known_siblings_in_this_run() -> None:
    original = faux_tool_call("start_tool_job", {}, id="job")
    other = faux_tool_call("write", {}, id="side-effect")
    turn = faux_assistant_message([original, other], stop_reason="tool_use")
    turn.run_id = "run"
    reply = ToolResultMessage(tool_name=other.name, tool_call_id=other.id, content=[], run_id="run")
    assert missing_calls([turn, reply], "run") == [original]
    assert not missing_calls([turn], "run")
    assert not missing_calls([turn, reply, reply], "run")
    assert not missing_calls([turn, reply.model_copy(update={"run_id": "other"})], "run")
    assert not missing_calls([turn, reply.model_copy(update={"tool_name": "read"})], "run")
