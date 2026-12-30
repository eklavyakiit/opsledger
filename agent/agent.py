
from google.adk.agents import Agent
from .config import get_model
from .guardrails import after_agent, after_model, after_tool, before_agent, before_model, before_tool
from .instructions import AGENT_INSTRUCTIONS
from .tools import operational_tools


root_agent = Agent(
    name="opsledger_agent",
    model=get_model(),
    description="An intelligent operational support agent.",
    instruction=AGENT_INSTRUCTIONS,
    tools=operational_tools,
    before_agent_callback=before_agent,
    before_model_callback=before_model,
    after_model_callback=after_model,
    before_tool_callback=before_tool,
    after_tool_callback=after_tool,
    after_agent_callback=after_agent,
)
