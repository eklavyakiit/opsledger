
from google.adk.agents import Agent
from .config import get_model, validate_credentials
from .guardrails import after_agent, after_model, after_tool, before_agent, before_model, before_tool
from .instructions import AGENT_INSTRUCTIONS
from .tools import operational_tools


configured_model = get_model()


def before_configured_model(callback_context, llm_request):
    response = before_model(callback_context, llm_request)
    if response is None and root_agent.model is configured_model:
        validate_credentials()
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
