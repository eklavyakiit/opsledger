"""Observe ADK tool callbacks without replacing arguments or results."""

from google.adk.plugins.base_plugin import BasePlugin

from execution_trace import _tool, record_trace, trace_for_session


class ExecutionTracePlugin(BasePlugin):
    def __init__(self):
        super().__init__(name="opsledger_execution_trace")

    async def after_model_callback(self, *, callback_context, llm_response):
        trace = trace_for_session(callback_context.session)
        if trace is not None:
            trace.model_response(llm_response)

    async def on_model_error_callback(self, *, callback_context, llm_request, error):
        trace = trace_for_session(callback_context.session)
        if trace is not None:
            trace.model_error()

    async def before_tool_callback(self, *, tool, tool_args, tool_context):
        trace = trace_for_session(tool_context.session)
        if trace is not None:
            confirmation = tool_context.tool_confirmation
            step = trace.tool_started(id(tool_context), tool.name, tool_args,
                                      confirmation.confirmed if confirmation is not None else None)
            _tool.set(step)

    async def after_tool_callback(self, *, tool, tool_args, tool_context, result):
        trace = trace_for_session(tool_context.session)
        if trace is not None:
            if tool.name == "search_policy" and isinstance(result, dict):
                chunks = result.get("data") or []
                status = "retrieved" if chunks else "unavailable" if result.get("status") == "unavailable" else "no_evidence"
                record_trace("policy_retrieval", status=status, chunks=chunks)
            trace.tool_finished(id(tool_context), result=result)
            _tool.set(None)

    async def on_tool_error_callback(self, *, tool, tool_args, tool_context, error):
        trace = trace_for_session(tool_context.session)
        if trace is not None:
            trace.tool_finished(id(tool_context), error=error, call_id=tool_context.function_call_id)
            _tool.set(None)
