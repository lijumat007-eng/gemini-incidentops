"""
Offline stand-in for Gemini inside ADK (ADK migration Phase 2).

With ``GEMINI_MODE=mock`` the classify and RCA agents still run through the real ADK ``Runner``
(session, events, output_schema validation, callbacks); only the model call is replaced by this class,
which returns a deterministic answer. That keeps local runs and tests offline while exercising the same
code path as live mode.
"""
from typing import Any, AsyncGenerator, Callable

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types


class WarRoomPolicyLlm(BaseLlm):
    """
    Offline stand-in for the War Room model: picks tools from what the engineer said, using the same
    whole-word intent rules as the text War Room (VoiceWarRoomBridge.detect_redirection_intent).

    Plan for one user turn: query_audit_table (if they asked for an audit check), show_on_screen (if they
    asked to see a panel), send_rca_email (if they asked for the fix/email). It issues one call at a time,
    then answers with a short summary once every planned tool has responded. Used by the ADK eval in mock
    mode; with GEMINI_MODE=live/adc the eval scores the real Gemini model instead.
    """

    model: str = "incidentops-war-room-policy"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        from app.agents.voice_war_room import VoiceWarRoomBridge

        contents = list(llm_request.contents or [])
        # The engineer's latest message, and the tool results returned since then.
        user_idx = max(
            (i for i, c in enumerate(contents)
             if c.role == "user" and any(getattr(p, "text", None) for p in (c.parts or []))),
            default=-1,
        )
        user_text = " ".join(p.text for p in contents[user_idx].parts if getattr(p, "text", None)) if user_idx >= 0 else ""
        answered = [
            p.function_response.name
            for c in contents[user_idx + 1:]
            for p in (c.parts or [])
            if getattr(p, "function_response", None) is not None
        ]

        bridge = VoiceWarRoomBridge.__new__(VoiceWarRoomBridge)  # only the stateless intent rules are used
        intent = bridge.detect_redirection_intent(user_text)
        panel = bridge.detect_screen_panel(user_text) if hasattr(bridge, "detect_screen_panel") else None
        plan: list[tuple[str, dict[str, Any]]] = []
        remedy = bridge.detect_remedy_intent(user_text)
        if remedy:
            # A named remedy ("just force success") replaces the generic "send the fix email".
            plan.append(("propose_remedy", {"remedy": remedy, "reason": user_text[:120]}))
            intent = {**intent, "wants_email": False}
        if intent["wants_audit_check"]:
            plan.append(("query_audit_table", {"reason": user_text[:120]}))
        if panel and not intent["wants_audit_check"]:
            plan.append(("show_on_screen", {"panel": panel}))
        if intent["wants_email"]:
            plan.append(("send_rca_email", {"notes": user_text[:120]}))

        pending = [(name, args) for name, args in plan if name not in answered]
        if pending:
            name, args = pending[0]
            yield LlmResponse(content=types.Content(role="model", parts=[
                types.Part(function_call=types.FunctionCall(name=name, args=args))
            ]))
            return
        summary = "Done: " + ", ".join(answered) if answered else "Here is what the evidence shows so far."
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=summary)]), turn_complete=True)


class ScriptedLlm(BaseLlm):
    """A BaseLlm whose reply text comes from ``responder(llm_request)``."""

    model: str = "incidentops-mock-llm"
    responder: Any = None  # Callable[[LlmRequest], str]

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        responder: Callable[[LlmRequest], str] = self.responder
        text = responder(llm_request) if responder else ""
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text=text)]),
            turn_complete=True,
        )
