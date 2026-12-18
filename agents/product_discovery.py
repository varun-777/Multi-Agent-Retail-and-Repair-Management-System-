import json
import logging
from functools import lru_cache

from langchain.agents import create_agent
from langchain.agents.middleware import ToolCallLimitMiddleware
from langchain_core.messages import HumanMessage, ToolMessage

from agents.llm import get_llm, make_role_prompt_middleware
from agents.prompts import PRODUCT_DISCOVERY_PROMPT
from security.context import AgentRuntimeContext
from tools.product_tools import (
    check_product_compatibility,
    compare_products,
    filter_products_by_budget,
    get_active_offers,
    get_product_specs,
    list_product_categories,
    search_products,
)

log = logging.getLogger("city_computers")


@lru_cache(maxsize=1)
def get_product_discovery_agent():
    return create_agent(
        model=get_llm(),
        tools=[
            list_product_categories,
            search_products,
            get_product_specs,
            filter_products_by_budget,
            compare_products,
            check_product_compatibility,
            get_active_offers,
        ],
        system_prompt=PRODUCT_DISCOVERY_PROMPT,
        context_schema=AgentRuntimeContext,
        middleware=[
            make_role_prompt_middleware(PRODUCT_DISCOVERY_PROMPT),
            ToolCallLimitMiddleware(run_limit=5),
        ],
        name="product_discovery_agent",
    )


def run_product_discovery_task(task: str, context: AgentRuntimeContext) -> str:
    """Execute a Product Discovery subagent task against the MySQL catalogue."""
    try:
        agent = get_product_discovery_agent()
        result = agent.invoke(
            {"messages": [HumanMessage(content=task)]},
            context=context,
        )
        reply = result["messages"][-1].content
        tool_artifacts = [
            m.content for m in result["messages"] if isinstance(m, ToolMessage)
        ]
        return json.dumps({"ok": True, "agent": "product_discovery", "reply": reply, "tool_outputs": tool_artifacts})
    except Exception:
        log.exception("ProductDiscoveryAgent failed")
        return json.dumps({"ok": False, "agent": "product_discovery", "error": "Product discovery agent encountered an error."})
