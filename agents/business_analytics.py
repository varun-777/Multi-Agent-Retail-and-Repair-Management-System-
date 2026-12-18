import json
import logging
from functools import lru_cache

from langchain.agents import create_agent
from langchain.agents.middleware import ToolCallLimitMiddleware
from langchain_core.messages import HumanMessage, ToolMessage

from agents.llm import get_llm, make_role_prompt_middleware
from agents.prompts import BUSINESS_ANALYTICS_PROMPT
from security.context import AgentRuntimeContext
from tools.analytics_tools import (
    generate_and_email_business_report,
    get_daily_sales,
    get_frequently_ordered_products,
    get_low_stock_summary,
    get_monthly_sales,
    get_weekly_sales,
)

log = logging.getLogger("city_computers")


@lru_cache(maxsize=1)
def get_business_analytics_agent():
    return create_agent(
        model=get_llm(),
        tools=[
            get_daily_sales,
            get_weekly_sales,
            get_monthly_sales,
            get_frequently_ordered_products,
            get_low_stock_summary,
            generate_and_email_business_report,
        ],
        system_prompt=BUSINESS_ANALYTICS_PROMPT,
        context_schema=AgentRuntimeContext,
        middleware=[
            make_role_prompt_middleware(BUSINESS_ANALYTICS_PROMPT),
            ToolCallLimitMiddleware(run_limit=5),
        ],
        name="business_analytics_agent",
    )


def run_business_analytics_task(task: str, context: AgentRuntimeContext) -> str:
    """Execute an owner-only Business Analytics subagent task."""
    if context.role != "owner":
        return json.dumps(
            {
                "ok": False,
                "agent": "business_analytics",
                "error": "Unauthorized: business analytics are restricted to the store owner.",
            }
        )
    try:
        agent = get_business_analytics_agent()
        result = agent.invoke(
            {"messages": [HumanMessage(content=task)]},
            context=context,
        )
        reply = result["messages"][-1].content
        tool_artifacts = [
            m.content for m in result["messages"] if isinstance(m, ToolMessage)
        ]
        return json.dumps({"ok": True, "agent": "business_analytics", "reply": reply, "tool_outputs": tool_artifacts})
    except Exception:
        log.exception("BusinessAnalyticsAgent failed")
        return json.dumps({"ok": False, "agent": "business_analytics", "error": "Business analytics agent encountered an error."})
