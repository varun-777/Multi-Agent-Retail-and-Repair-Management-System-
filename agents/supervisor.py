import json
import logging
from functools import lru_cache

from langchain.agents import create_agent
from langchain.agents.middleware import ToolCallLimitMiddleware
from langchain.tools import ToolRuntime, tool
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from agents.business_analytics import run_business_analytics_task
from agents.customer_support import run_customer_support_task
from agents.inventory import run_inventory_task
from agents.llm import get_llm, make_role_prompt_middleware
from agents.offer_campaign import run_offer_campaign_task
from agents.order_management import run_order_management_task, run_owner_booking_task
from agents.product_discovery import run_product_discovery_task
from agents.prompts import CUSTOMER_SUPERVISOR_PROMPT, OWNER_SUPERVISOR_PROMPT
from agents.repair_assistance import run_repair_assistance_task
from database.connection import log_audit
from security.context import AgentRuntimeContext

log = logging.getLogger("city_computers")

OUT_OF_SCOPE_RESPONSE = (
    "I'm here to help with City Computers products and services. "
    "I can assist with product information, recommendations, technical guidance, orders and repairs."
)


def _extract_context(runtime: ToolRuntime) -> AgentRuntimeContext:
    ctx = getattr(runtime, "context", None)
    if isinstance(ctx, AgentRuntimeContext):
        return ctx
    return AgentRuntimeContext(role="public", thread_id="unknown")


@tool
def ask_customer_support(task: str, runtime: ToolRuntime) -> str:
    """Delegate FAQ, store hours, location, delivery, warranty, return, or general shop enquiries to the Customer Support Agent."""
    return run_customer_support_task(task, _extract_context(runtime))


@tool
def ask_product_discovery(task: str, runtime: ToolRuntime) -> str:
    """Delegate product categories, catalogue browsing, specific specs, budget recommendations, comparisons, compatibility, or active discounts to the Product Discovery Agent."""
    return run_product_discovery_task(task, _extract_context(runtime))


@tool
def ask_inventory(task: str, runtime: ToolRuntime) -> str:
    """Delegate availability checks (customer yes/no) or exact stock queries (owner only) to the Inventory Agent."""
    ctx = _extract_context(runtime)
    if ctx.role == "public":
        log_audit("public", None, "UNAUTHORIZED_AGENT_DELEGATION", "agent", "inventory", {"task": task[:120]}, "DENIED")
        return json.dumps({"ok": False, "error": "Please log in to check product availability."})
    return run_inventory_task(task, ctx)


@tool
def ask_order_management(task: str, runtime: ToolRuntime) -> str:
    """Delegate customer order calculation, validation, pending order creation with pickup date, pickup date changes, order cancellation, or order status lookup to the Order Management Agent (requires customer login)."""
    ctx = _extract_context(runtime)
    if ctx.role != "customer":
        log_audit(ctx.role, str(ctx.customer_id) if ctx.customer_id else None, "UNAUTHORIZED_AGENT_DELEGATION", "agent", "order_management", {"task": task[:120]}, "DENIED")
        return json.dumps({"ok": False, "error": "Customer login is required before placing or checking orders."})
    return run_order_management_task(task, ctx)


@tool
def ask_owner_booking(task: str, runtime: ToolRuntime) -> str:
    """Delegate confirmed owner product bookings/reservations or marking orders collected directly (OWNER ONLY via Telegram)."""
    ctx = _extract_context(runtime)
    if ctx.role != "owner":
        log_audit(ctx.role, str(ctx.customer_id) if ctx.customer_id else None, "UNAUTHORIZED_OWNER_BOOKING", "agent", "owner_booking", {"task": task[:120]}, "DENIED")
        return json.dumps({"ok": False, "error": "Unauthorized: owner booking is restricted to the store owner."})
    return run_owner_booking_task(task, ctx)


@tool
def ask_cancelled_orders(task: str, runtime: ToolRuntime) -> str:
    """Delegate owner queries for cancelled orders (all, today's, weekly, custom range, or by Order ID) or marking orders collected (OWNER ONLY via Telegram)."""
    ctx = _extract_context(runtime)
    if ctx.role != "owner":
        log_audit(ctx.role, str(ctx.customer_id) if ctx.customer_id else None, "UNAUTHORIZED_CANCELLED_ORDERS_ACCESS", "agent", "owner_booking", {"task": task[:120]}, "DENIED")
        return json.dumps({"ok": False, "error": "Unauthorized: viewing cancelled orders is restricted to the store owner."})
    return run_owner_booking_task(task, ctx)


@tool
def ask_repair_assistance(task: str, runtime: ToolRuntime) -> str:
    """Delegate repair ID validation and repair ticket progress enquiries to the Repair Assistance Agent (requires login)."""
    ctx = _extract_context(runtime)
    if ctx.role == "public":
        log_audit("public", None, "UNAUTHORIZED_AGENT_DELEGATION", "agent", "repair_assistance", {"task": task[:120]}, "DENIED")
        return json.dumps({"ok": False, "error": "Please log in to check your repair ticket status."})
    return run_repair_assistance_task(task, ctx)


@tool
def ask_business_analytics(task: str, runtime: ToolRuntime) -> str:
    """Delegate daily/weekly/monthly sales reports, top-ordered products, low-stock summaries, AND emailing generated PDF business reports to the Business Analytics Agent (owner only)."""
    ctx = _extract_context(runtime)
    if ctx.role != "owner":
        log_audit(
            ctx.role,
            str(ctx.customer_id) if ctx.customer_id else None,
            "UNAUTHORIZED_ANALYTICS_ACCESS",
            "agent",
            "business_analytics",
            {"task": task[:120]},
            "DENIED",
        )
        return json.dumps({"ok": False, "error": "Unauthorized: business analytics are available to the owner only."})
    return run_business_analytics_task(task, ctx)


@tool
def ask_offer_campaign(task: str, runtime: ToolRuntime) -> str:
    """Delegate promotional email drafting or active store discount creation to the Offer & Campaign Agent (owner only)."""
    ctx = _extract_context(runtime)
    if ctx.role != "owner":
        log_audit(
            ctx.role,
            str(ctx.customer_id) if ctx.customer_id else None,
            "UNAUTHORIZED_OFFER_ACCESS",
            "agent",
            "offer_campaign",
            {"task": task[:120]},
            "DENIED",
        )
        return json.dumps({"ok": False, "error": "Unauthorized: offer management is available to the owner only."})
    return run_offer_campaign_task(task, ctx)


@lru_cache(maxsize=4)
def get_supervisor_agent(role: str):
    """Build separate role-scoped Customer vs Owner Supervisors."""
    if role == "owner":
        tools = [
            ask_business_analytics,
            ask_offer_campaign,
            ask_inventory,
            ask_product_discovery,
            ask_owner_booking,
            ask_cancelled_orders,
            ask_repair_assistance,
            ask_customer_support,
        ]
        prompt = OWNER_SUPERVISOR_PROMPT
        name = "owner_supervisor"
    elif role in ("customer", "technician"):
        tools = [
            ask_customer_support,
            ask_product_discovery,
            ask_inventory,
            ask_order_management,
            ask_repair_assistance,
        ]
        prompt = CUSTOMER_SUPERVISOR_PROMPT
        name = f"customer_supervisor_{role}"
    else:
        tools = [
            ask_customer_support,
            ask_product_discovery,
        ]
        prompt = CUSTOMER_SUPERVISOR_PROMPT
        name = "customer_supervisor_public"

    return create_agent(
        model=get_llm(),
        tools=tools,
        system_prompt=prompt,
        context_schema=AgentRuntimeContext,
        middleware=[
            make_role_prompt_middleware(prompt),
            ToolCallLimitMiddleware(run_limit=8),
        ],
        name=name,
    )


def _extract_turn_artifacts(messages: list[BaseMessage]) -> dict:
    """Inspect ToolMessages produced in this turn to extract verified order/campaign records."""
    pending_orders: list[dict] = []
    draft_campaigns: list[dict] = []

    for msg in messages:
        if not isinstance(msg, ToolMessage):
            continue
        try:
            outer = json.loads(msg.content) if isinstance(msg.content, str) else msg.content
        except Exception:
            continue
        if not isinstance(outer, dict):
            continue

        outputs = outer.get("tool_outputs") or []
        for entry in outputs:
            if isinstance(entry, str):
                try:
                    entry = json.loads(entry)
                except Exception:
                    continue
            if not isinstance(entry, dict) or not entry.get("ok"):
                continue

            if "order_number" in entry and entry.get("status") == "PENDING" and "order_id" in entry:
                pending_orders.append(entry)
            if "campaign_id" in entry and entry.get("status") == "DRAFT":
                draft_campaigns.append(entry)

    return {
        "pending_orders": pending_orders,
        "draft_campaigns": draft_campaigns,
    }


def run_supervisor_turn(
    *,
    user_message: str,
    history: list[dict],
    context: AgentRuntimeContext,
    max_history: int = 8,
) -> dict:
    """Run one turn through the Customer or Owner Supervisor Agent using verified history and context."""
    lc_messages: list[BaseMessage] = []
    for item in history[-max_history:]:
        role = item.get("sender_role")
        content = item.get("content", "")
        if not content:
            continue
        if role == "user":
            lc_messages.append(HumanMessage(content=content))
        elif role == "assistant":
            lc_messages.append(AIMessage(content=content))

    lc_messages.append(HumanMessage(content=user_message))

    supervisor = get_supervisor_agent(context.role)
    result = supervisor.invoke({"messages": lc_messages}, context=context)

    reply = ""
    for msg in reversed(result["messages"]):
        if isinstance(msg, AIMessage) and msg.content:
            reply = str(msg.content)
            break

    artifacts = _extract_turn_artifacts(result["messages"])
    return {
        "reply": reply or "I could not process that request. Please try again.",
        "pending_orders": artifacts["pending_orders"],
        "draft_campaigns": artifacts["draft_campaigns"],
    }
