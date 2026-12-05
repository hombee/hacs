"""Handle gateway tool requests after Assist supplies the user's HA context."""

import asyncio
import json
from dataclasses import replace
from functools import partial

from aiohttp import ClientError
from homeassistant.components import conversation
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent, llm

from . import assist_history
from .assist_client import ActionOutcome, AssistRequestError
from .assist_conversation import decode_response


def _home_context(offset, tools, context, chat_log):
    if type(offset) is not int or offset < 0:
        return {"error": "Invalid context offset."}
    catalog = json.dumps(
        {
            "tools": [t["function"] for t in tools],
            "room": context["areaId"],
            "instructions": chat_log.content[0].content,
        },
        ensure_ascii=False,
    )
    end = offset + 10000
    return {
        "page": catalog[offset:end],
        "next_offset": end if end < len(catalog) else None,
    }


async def _call_native(call, chat_log, agent_id, actions, native_tools):
    args = call["args"]
    call_id = call["id"]
    try:
        arguments = json.loads(args["arguments"])
        if not isinstance(arguments, dict):
            raise ValueError("Expected an object")
        native_tool = native_tools[args["name"]]
        request = llm.ToolInput(
            id=call_id, tool_name=native_tool.name, tool_args=arguments
        )
        content = conversation.AssistantContent(agent_id=agent_id, tool_calls=[request])
        if assist_history.may_mutate(native_tool):
            actions[call_id] = ActionOutcome.UNKNOWN
        else:
            actions.pop(call_id, None)
        async for result in chat_log.async_add_assistant_content(content):
            data = assist_history.TOOL_RESULTS.data(result)
            error = assist_history.TOOL_RESULTS.error(result)
            assist_history.record_native_outcome(actions, call_id, data, error=error)
            return {"result": data, "error": error}
        raise ValueError("Missing tool result")
    except ValueError, TypeError, KeyError, HomeAssistantError:
        return {"error": "Home Assistant could not execute that tool."}


async def _reply(live, on_tool, on_text):
    try:
        async with asyncio.timeout(90):
            follow_up = await live.reply(on_tool, on_text)
    except BaseException as error:
        await live.close()
        if isinstance(error, TimeoutError) or (
            isinstance(error, ExceptionGroup) and error.subgroup(TimeoutError)
        ):
            raise AssistRequestError("voice_live_timeout", "conversation") from error
        if isinstance(error, (ClientError, OSError)) or (
            isinstance(error, ExceptionGroup) and error.subgroup((ClientError, OSError))
        ):
            raise AssistRequestError(
                "voice_live_disconnected", "conversation"
            ) from error
        if isinstance(error, (HomeAssistantError, ExceptionGroup, ValueError)):
            raise AssistRequestError(
                "voice_live_protocol_error", "conversation"
            ) from error
        raise
    outcomes = set(live.turn.actions.values())
    if ActionOutcome.UNKNOWN in outcomes:
        await live.close()
        raise AssistRequestError("voice_tool_outcome_unknown", "conversation")
    if outcomes == {ActionOutcome.CONFIRMED, ActionOutcome.NOT_DISPATCHED}:
        await live.close()
        raise AssistRequestError("voice_actions_not_dispatched", "conversation")
    return follow_up


async def live_conversation(client, live, user_input, chat_log, *, tools, context):
    api = chat_log.llm_api
    native_tools = {tool.name: tool for tool in api.tools} if api else {}
    actions = live.turn.actions
    user_index = len(chat_log.content) - 1
    original_input = chat_log.content[user_index]
    local_attempted = False
    local_matched = False

    async def match_sentence(call_id):
        nonlocal local_attempted, local_matched
        if not live.final_transcript or not live.transcript.strip():
            actions.pop(call_id)
            return {"matched": False}
        if local_attempted or api is None:
            return {"error": "Local matching is unavailable or already attempted."}
        local_attempted = True
        actions[call_id] = ActionOutcome.UNKNOWN
        response = await conversation.async_handle_intents(
            client.hass, replace(user_input, text=live.transcript.strip()), chat_log
        )
        local_matched = response is not None
        data = response.as_dict() if response else None
        if response is None or response.error_code in (
            intent.IntentResponseErrorCode.NO_INTENT_MATCH,
            intent.IntentResponseErrorCode.NO_VALID_TARGETS,
        ):
            actions.pop(call_id)
        else:
            assist_history.record_native_outcome(actions, call_id, data)
        return {"matched": local_matched, "response": data}

    async def tool(call):
        name = call["name"]
        args = call["args"]
        call_id = call["id"]
        if name == "home_command":
            return await match_sentence(call_id)
        if name == "end_conversation":
            return {"ended": True}
        if name == "home_context":
            return _home_context(args.get("offset", 0), tools, context, chat_log)
        if name == "hombee_request":
            # Preserve the cloud agent's authorization, tool policy and mutation IDs.
            request = args["request"]
            actions[call_id] = ActionOutcome.UNKNOWN
            result = await client.request(
                "conversation",
                {
                    "messages": [{"role": "user", "content": request}],
                    "tools": [],
                    "context": context,
                },
            )
            history, answer, _ = decode_response(
                result, user_input.agent_id, set(), set(), set()
            )
            assist_history.record_cloud_outcomes(actions, call_id, history)
            for item in history:
                chat_log.async_add_assistant_content_without_tools(item)
            return {"answer": answer.content}
        if name != "call_home_tool" or api is None or local_matched:
            return {"error": "Tool unavailable."}
        return await _call_native(
            call, chat_log, user_input.agent_id, actions, native_tools
        )

    follow_up = await _reply(
        live, tool, partial(live.output.transcript, chat_log=chat_log)
    )
    if (
        isinstance(original_input, conversation.UserContent)
        and live.final_transcript
        and live.transcript.strip()
        and live.transcript.strip() != original_input.content
    ):
        chat_log.content[user_index] = replace(
            original_input, content=live.transcript.strip()
        )
    chat_log.async_add_assistant_content_without_tools(
        conversation.AssistantContent(
            agent_id=user_input.agent_id, content=live.spoken.strip()
        )
    )
    response = intent.IntentResponse(language=user_input.language)
    if live.size:
        response.async_set_speech(live.spoken.strip() or " ")
    else:
        await live.close()
        client.log_voice_outcome(
            "voice_completed_silently", "conversation", failed=False
        )
        if ActionOutcome.CONFIRMED not in actions.values():
            response.response_type = intent.IntentResponseType.QUERY_ANSWER
        response.async_set_speech("")
    return conversation.ConversationResult(
        response=response,
        conversation_id=chat_log.conversation_id,
        continue_conversation=follow_up,
    )
