
from google.adk.agents import Agent
from .config import get_model, validate_credentials
from .guardrails import after_agent, after_model, after_tool, before_agent, before_model, before_tool
from .instructions import AGENT_INSTRUCTIONS
from .tools import operational_tools
from execution_trace import trace_for_session


configured_model = get_model()


def before_configured_model(callback_context, llm_request):
    trace = trace_for_session(callback_context.session)
    if trace is not None:
        trace.model_boundary()
    response = before_model(callback_context, llm_request)
    if response is None and root_agent.model is configured_model:
        validate_credentials()
    if response is None and trace is not None:
        trace.model_started(llm_request.model or root_agent.canonical_model.model)
    return response


root_agent = Agent(
    name="opsledger_agent",
    model=configured_model,
    description="An intelligent operational support agent.",
    instruction=AGENT_INSTRUCTIONS,
    tools=operational_tools,
    before_agent_callback=before_agent,
    before_model_callback=before_configured_model,
    after_model_callback=after_model,
    before_tool_callback=before_tool,
    after_tool_callback=after_tool,
    after_agent_callback=after_agent,
)
