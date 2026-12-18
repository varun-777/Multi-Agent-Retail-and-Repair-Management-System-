import json
import logging
from functools import lru_cache

from langchain.agents import create_agent
from langchain.agents.middleware import ToolCallLimitMiddleware
from langchain_core.messages import HumanMessage, ToolMessage

from agents.llm import get_llm, make_role_prompt_middleware
from agents.prompts import CUSTOMER_INVENTORY_PROMPT, OWNER_INVENTORY_PROMPT
from security.context import AgentRuntimeContext
from tools.inventory_tools import (
    check_inventory,
    get_exact_inventory_levels,
    get_low_stock_products,
    validate_stock_for_order,
)

log = logging.getLogger("city_computers")


@lru_cache(maxsize=1)
def get_customer_inventory_agent():
    """Customer inventory agent has ONLY boolean availability tools (never stock counts)."""
    return create_agent(
        model=get_llm(),
        tools=[check_inventory, validate_stock_for_order],
        system_prompt=CUSTOMER_INVENTORY_PROMPT,
        context_schema=AgentRuntimeContext,
        middleware=[
            make_role_prompt_middleware(CUSTOMER_INVENTORY_PROMPT),
            ToolCallLimitMiddleware(run_limit=4),
        ],
        name="customer_inventory_agent",
    )


@lru_cache(maxsize=1)
def get_owner_inventory_agent():
    """Owner inventory agent has authorized exact-stock and low-stock tools."""
    return create_agent(
        model=get_llm(),
        tools=[
            get_exact_inventory_levels,
            get_low_stock_products,
            check_inventory,
            validate_stock_for_order,
        ],
        system_prompt=OWNER_INVENTORY_PROMPT,
        context_schema=AgentRuntimeContext,
        middleware=[
            make_role_prompt_middleware(OWNER_INVENTORY_PROMPT),
            ToolCallLimitMiddleware(run_limit=4),
        ],
        name="owner_inventory_agent",
    )


def run_inventory_task(task: str, context: AgentRuntimeContext) -> str:
    """Execute an Inventory subagent task with strict role separation."""
    if context.role == "public":
        return json.dumps(
            {
                "ok": False,
                "agent": "inventory",
                "error": "Authentication required. Please log in to check product availability.",
            }
        )
    try:
        agent = (
            get_owner_inventory_agent()
            if context.role == "owner"
            else get_customer_inventory_agent()
        )
        result = agent.invoke(
            {"messages": [HumanMessage(content=task)]},
            context=context,
        )
        reply = result["messages"][-1].content
        tool_artifacts = [
            m.content for m in result["messages"] if isinstance(m, ToolMessage)
        ]
        return json.dumps({"ok": True, "agent": "inventory", "reply": reply, "tool_outputs": tool_artifacts})
    except Exception:
        log.exception("InventoryAgent failed")
        return json.dumps({"ok": False, "agent": "inventory", "error": "Inventory agent encountered an error."})
