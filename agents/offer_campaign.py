import json
import logging
from functools import lru_cache

from langchain.agents import create_agent
from langchain.agents.middleware import ToolCallLimitMiddleware
from langchain_core.messages import HumanMessage, ToolMessage

from agents.llm import get_llm, make_role_prompt_middleware
from agents.prompts import OFFER_CAMPAIGN_PROMPT
from security.context import AgentRuntimeContext
from tools.email_tools import create_active_offer, draft_promotional_campaign

log = logging.getLogger("city_computers")


@lru_cache(maxsize=1)
def get_offer_campaign_agent():
    return create_agent(
        model=get_llm(),
        tools=[draft_promotional_campaign, create_active_offer],
        system_prompt=OFFER_CAMPAIGN_PROMPT,
        context_schema=AgentRuntimeContext,
        middleware=[
            make_role_prompt_middleware(OFFER_CAMPAIGN_PROMPT),
            ToolCallLimitMiddleware(run_limit=4),
        ],
        name="offer_campaign_agent",
    )


def run_offer_campaign_task(task: str, context: AgentRuntimeContext) -> str:
    """Execute an owner-only Offer & Promotional Campaign drafting task."""
    if context.role != "owner":
        return json.dumps(
            {
                "ok": False,
                "agent": "offer_campaign",
                "error": "Unauthorized: promotional offer management is restricted to the store owner.",
            }
        )
    try:
        agent = get_offer_campaign_agent()
        result = agent.invoke(
            {"messages": [HumanMessage(content=task)]},
            context=context,
        )
        reply = result["messages"][-1].content
        tool_artifacts = []
        for m in result["messages"]:
            if isinstance(m, ToolMessage):
                try:
                    tool_artifacts.append(json.loads(m.content))
                except Exception:
                    tool_artifacts.append(m.content)
        return json.dumps(
            {
                "ok": True,
                "agent": "offer_campaign",
                "reply": reply,
                "tool_outputs": tool_artifacts,
            }
        )
    except Exception:
        log.exception("OfferCampaignAgent failed")
        return json.dumps({"ok": False, "agent": "offer_campaign", "error": "Offer campaign agent encountered an error."})
