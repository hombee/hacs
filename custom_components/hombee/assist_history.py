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
        data = TOOL_RESULTS.data(item)
        if not data.get("mutationId") and not data.get("truncated"):
            continue
        actions[item.tool_call_id] = (
            ActionOutcome.CONFIRMED
            if data.get("mutationId") and data.get("status") == "applied"
            else ActionOutcome.UNKNOWN
        )


class ToolResultAdapter:
    """Select the HA result API once, without using deprecated result properties."""

    def __init__(self, content_type, result_type) -> None:
        self._content_type = content_type
        self._result_type = result_type

    def create(self, agent_id, call_id, name, data):
        """Create cloud history in the native result representation."""
        result = (
            {"tool_result": data}
            if self._result_type is None
            else {"result": self._result_type(data=data, error=bool(data.get("error")))}
        )
        return self._content_type(
            agent_id=agent_id, tool_call_id=call_id, tool_name=name, **result
        )

    def data(self, content):
        """Read both native and external results without a deprecated API call."""
        return content.tool_result if self._result_type is None else content.result.data

    def error(self, content) -> bool:
        """Preserve native failures even when the result data has no error key."""
        return (
            bool(content.tool_result.get("error"))
            if self._result_type is None
            else bool(content.result.error)
        )


# HA 2026.10 introduced llm.ToolResult; 2026.9 stores the result dictionary directly.
TOOL_RESULTS = ToolResultAdapter(
    conversation.ToolResultContent, getattr(llm, "ToolResult", None)
)
