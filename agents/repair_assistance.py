import json
import logging
from functools import lru_cache

from langchain.agents import create_agent
from langchain.agents.middleware import ToolCallLimitMiddleware
from langchain_core.messages import HumanMessage, ToolMessage

from agents.llm import get_llm, make_role_prompt_middleware
from agents.prompts import REPAIR_ASSISTANCE_PROMPT
from security.context import AgentRuntimeContext
from tools.repair_tools import get_repair_status, validate_repair_id

log = logging.getLogger("city_computers")


@lru_cache(maxsize=1)
def get_repair_assistance_agent():
    return create_agent(
        model=get_llm(),
        tools=[validate_repair_id, get_repair_status],
        system_prompt=REPAIR_ASSISTANCE_PROMPT,
        context_schema=AgentRuntimeContext,
        middleware=[
            make_role_prompt_middleware(REPAIR_ASSISTANCE_PROMPT),
            ToolCallLimitMiddleware(run_limit=4),
        ],
        name="repair_assistance_agent",
    )


def run_repair_assistance_task(task: str, context: AgentRuntimeContext) -> str:
    """Execute a Repair Assistance subagent task with customer ownership validation."""
    if context.role == "public" or (context.role == "customer" and context.customer_id is None):
        return json.dumps(
            {
                "ok": False,
                "agent": "repair_assistance",
                "error": "Please log in to check your repair ticket progress.",
            }
        )
    try:
        agent = get_repair_assistance_agent()
        result = agent.invoke(
            {"messages": [HumanMessage(content=task)]},
            context=context,
        )
        reply = result["messages"][-1].content
        tool_artifacts = [
            m.content for m in result["messages"] if isinstance(m, ToolMessage)
        ]
        return json.dumps({"ok": True, "agent": "repair_assistance", "reply": reply, "tool_outputs": tool_artifacts})
    except Exception:
        log.exception("RepairAssistanceAgent failed")
        return json.dumps({"ok": False, "agent": "repair_assistance", "error": "Repair assistance agent encountered an error."})
