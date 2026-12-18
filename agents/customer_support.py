import json
import logging
from functools import lru_cache

from langchain.agents import create_agent
from langchain.agents.middleware import ToolCallLimitMiddleware
from langchain_core.messages import HumanMessage, ToolMessage

from agents.llm import get_llm, make_role_prompt_middleware
from agents.prompts import CUSTOMER_SUPPORT_PROMPT
from security.context import AgentRuntimeContext
from tools.customer_tools import get_business_info, search_shop_faqs

log = logging.getLogger("city_computers")


@lru_cache(maxsize=1)
def get_customer_support_agent():
    return create_agent(
        model=get_llm(),
        tools=[search_shop_faqs, get_business_info],
        system_prompt=CUSTOMER_SUPPORT_PROMPT,
        context_schema=AgentRuntimeContext,
        middleware=[
            make_role_prompt_middleware(CUSTOMER_SUPPORT_PROMPT),
            ToolCallLimitMiddleware(run_limit=4),
        ],
        name="customer_support_agent",
    )


def run_customer_support_task(task: str, context: AgentRuntimeContext) -> str:
    """Execute a Customer Support subagent task with verified runtime context."""
    try:
        agent = get_customer_support_agent()
        result = agent.invoke(
            {"messages": [HumanMessage(content=task)]},
            context=context,
        )
        reply = result["messages"][-1].content
        tool_artifacts = [
            m.content for m in result["messages"] if isinstance(m, ToolMessage)
        ]
        return json.dumps({"ok": True, "agent": "customer_support", "reply": reply, "tool_outputs": tool_artifacts})
    except Exception:
        log.exception("CustomerSupportAgent failed")
        return json.dumps({"ok": False, "agent": "customer_support", "error": "Customer support agent encountered an error."})
