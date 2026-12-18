import logging
from functools import lru_cache

from langchain.agents.middleware import ModelRequest, dynamic_prompt
from langchain_groq import ChatGroq

import config

log = logging.getLogger("city_computers")


@lru_cache(maxsize=1)
def get_llm() -> ChatGroq:
    """Lazily create the shared Groq chat model client."""
    if not config.GROQ_API_KEY:
        raise RuntimeError(
            "GROQ_API_KEY is missing from environment configuration.")
    return ChatGroq(
        model=config.GROQ_MODEL,
        temperature=0.2,
        max_retries=3,
        api_key=config.GROQ_API_KEY,
    )


def make_role_prompt_middleware(base_prompt: str):
    """Inject verified session authentication & role context into any agent's system prompt."""

    @dynamic_prompt
    def _role_prompt(request: ModelRequest) -> str:
        ctx = getattr(request.runtime, "context", None)
        role = getattr(ctx, "role", "public")
        channel = getattr(ctx, "channel", "web")
        today_str = config.get_local_today().isoformat()
        date_info = f"current_date={today_str}, timezone={config.TIMEZONE}"
        if role == "owner":
            banner = (
                f"\n\n[VERIFIED SESSION CONTEXT: channel={channel}, authenticated_role=OWNER, {date_info}. "
                "The caller is the authenticated store owner.]"
            )
        elif role in ("customer", "technician"):
            cname = getattr(ctx, "customer_name", "Customer")
            banner = (
                f"\n\n[VERIFIED SESSION CONTEXT: channel={channel}, authenticated_role={role.upper()}, {date_info}, "
                f"customer_name={cname}. User IS ALREADY LOGGED IN. Do NOT ask them to log in or provide email.]"
            )
        else:
            banner = (
                f"\n\n[VERIFIED SESSION CONTEXT: channel={channel}, authenticated_role=PUBLIC (NOT logged in), {date_info}. "
                "Require login ONLY for live availability checks, ordering, or repair lookups.]"
            )
        return base_prompt + banner

    return _role_prompt
