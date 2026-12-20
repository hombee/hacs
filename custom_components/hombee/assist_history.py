"""Bridge native HA tool-result history across the supported HA releases."""

from homeassistant.components import conversation
from homeassistant.helpers import llm

from .assist_client import ActionOutcome


def may_mutate(tool):
    """Use HA's read-only annotation when the installed version provides it."""
    return not getattr(getattr(tool, "annotations", None), "read_only", False)


def record_native_outcome(actions, call_id, data, *, error=False):
    """A local result can arrive even when forwarding it to the model fails."""
    if actions.get(call_id) != ActionOutcome.UNKNOWN or error:
        return
    response_type = data.get("response_type")
    if response_type == "query_answer":
        actions.pop(call_id)
        return
    results = data.get("data")
    if response_type in ("error", "partial_action_done") or (
        response_type == "action_done"
        and isinstance(results, dict)
        and results.get("failed")
    ):
        return
    if not data.get("error"):
        actions[call_id] = ActionOutcome.CONFIRMED


def record_cloud_outcomes(actions, pending_id, history):
    """Replace an outstanding cloud request with the mutation receipts it returned."""
    actions.pop(pending_id, None)
    for item in history:
        if not isinstance(item, conversation.ToolResultContent):
            continue
        data = item.result.data
        if not data.get("mutationId") and not data.get("truncated"):
            continue
        actions[item.tool_call_id] = (
            ActionOutcome.CONFIRMED
            if data.get("mutationId") and data.get("status") == "applied"
            else ActionOutcome.UNKNOWN
        )


def tool_result(agent_id, call_id, name, data):
    """Create an Assist history entry using the native tool result."""
    return conversation.ToolResultContent(
        agent_id=agent_id,
        tool_call_id=call_id,
        tool_name=name,
        result=llm.ToolResult(data=data, error=bool(data.get("error"))),
    )
