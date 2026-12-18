import json
import logging
from functools import lru_cache

from langchain.agents import create_agent
from langchain.agents.middleware import ToolCallLimitMiddleware
from langchain_core.messages import HumanMessage, ToolMessage

from agents.llm import get_llm, make_role_prompt_middleware
from agents.prompts import ORDER_MANAGEMENT_PROMPT, OWNER_BOOKING_PROMPT
from security.context import AgentRuntimeContext
from tools.order_tools import (
    add_quantity_to_pending_order,
    calculate_order_total,
    cancel_customer_order,
    change_order_pickup_date,
    create_owner_booking,
    create_pending_order,
    get_cancelled_orders,
    get_customer_orders_for_product,
    get_order_details,
    list_customer_orders,
    mark_order_collected,
    validate_order_request,
)

log = logging.getLogger("city_computers")


@lru_cache(maxsize=1)
def get_order_management_agent():
    return create_agent(
        model=get_llm(),
        tools=[
            calculate_order_total,
            validate_order_request,
            list_customer_orders,
            get_customer_orders_for_product,
            add_quantity_to_pending_order,
            create_pending_order,
            change_order_pickup_date,
            cancel_customer_order,
            get_order_details,
        ],
        system_prompt=ORDER_MANAGEMENT_PROMPT,
        context_schema=AgentRuntimeContext,
        middleware=[
            make_role_prompt_middleware(ORDER_MANAGEMENT_PROMPT),
            ToolCallLimitMiddleware(run_limit=6),
        ],
        name="order_management_agent",
    )


@lru_cache(maxsize=1)
def get_owner_booking_agent():
    return create_agent(
        model=get_llm(),
        tools=[create_owner_booking, get_order_details, get_cancelled_orders, mark_order_collected],
        system_prompt=OWNER_BOOKING_PROMPT,
        context_schema=AgentRuntimeContext,
        middleware=[
            make_role_prompt_middleware(OWNER_BOOKING_PROMPT),
            ToolCallLimitMiddleware(run_limit=5),
        ],
        name="owner_booking_agent",
    )


def run_order_management_task(task: str, context: AgentRuntimeContext) -> str:
    """Execute an Order Management subagent task for an authenticated customer."""
    if context.role != "customer" or context.customer_id is None:
        return json.dumps(
            {
                "ok": False,
                "agent": "order_management",
                "error": "Customer login is required before placing or checking orders.",
            }
        )
    try:
        agent = get_order_management_agent()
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
                "agent": "order_management",
                "reply": reply,
                "tool_outputs": tool_artifacts,
            }
        )
    except Exception:
        log.exception("OrderManagementAgent failed")
        return json.dumps({"ok": False, "agent": "order_management", "error": "Order management agent encountered an error."})


def run_owner_booking_task(task: str, context: AgentRuntimeContext) -> str:
    """Execute an owner-authorized booking task (OWNER ONLY)."""
    if context.role != "owner":
        return json.dumps(
            {
                "ok": False,
                "agent": "owner_booking",
                "error": "Owner authorization is required for direct owner bookings.",
            }
        )
    try:
        agent = get_owner_booking_agent()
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
                "agent": "owner_booking",
                "reply": reply,
                "tool_outputs": tool_artifacts,
            }
        )
    except Exception:
        log.exception("OwnerBookingAgent failed")
        return json.dumps({"ok": False, "agent": "owner_booking", "error": "Owner booking agent encountered an error."})
