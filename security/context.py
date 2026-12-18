import json
import uuid
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict

from database.connection import db_transaction, execute_query

RoleType = Literal["public", "customer", "technician", "owner"]
ChannelType = Literal["web", "telegram"]


class AgentRuntimeContext(BaseModel):
    """Server-verified execution context injected into LangChain ToolRuntime."""

    model_config = ConfigDict(frozen=True)

    role: RoleType
    thread_id: str
    channel: ChannelType = "web"
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    customer_email: Optional[str] = None
    owner_chat_id: Optional[int] = None
    request_nonce: Optional[str] = None


def create_customer_conversation(
    customer_id: int,
    title: Optional[str] = None,
) -> dict:
    """Create a new server-owned thread_id mapped strictly to customer_id."""
    tid = str(uuid.uuid4())
    with db_transaction() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO conversations
                    (thread_id, customer_id, channel, role_scope, title)
                VALUES (%s, %s, 'web', 'customer', %s)
                """,
                (tid, customer_id, (title or "New Chat")[:160]),
            )
            conv_id = cur.lastrowid
    return {
        "conversation_id": conv_id,
        "thread_id": tid,
        "customer_id": customer_id,
        "title": title or "New Chat",
    }


def list_customer_conversations(customer_id: int, limit: int = 20) -> list[dict]:
    return execute_query(
        """
        SELECT conversation_id, thread_id, title, created_at, updated_at
        FROM conversations
        WHERE customer_id = %s AND role_scope = 'customer'
        ORDER BY updated_at DESC
        LIMIT %s
        """,
        (customer_id, limit),
        fetch="all",
    )


def resolve_or_create_conversation(
    *,
    role: RoleType,
    customer_id: Optional[int] = None,
    requested_thread_id: Optional[str] = None,
    channel: ChannelType = "web",
) -> tuple[int, str]:
    """Resolve a thread_id ONLY if ownership matches; otherwise allocate a fresh server thread."""
    req_tid = requested_thread_id.strip() if isinstance(requested_thread_id, str) else ""

    if role in ("customer", "technician") and customer_id is not None:
        if req_tid:
            row = execute_query(
                """
                SELECT conversation_id, thread_id
                FROM conversations
                WHERE thread_id = %s AND customer_id = %s AND role_scope = 'customer'
                """,
                (req_tid, customer_id),
                fetch="one",
            )
            if row:
                return row["conversation_id"], row["thread_id"]

        # Reuse latest customer conversation only if no thread_id was requested
        if not req_tid:
            latest = execute_query(
                """
                SELECT conversation_id, thread_id
                FROM conversations
                WHERE customer_id = %s AND role_scope = 'customer'
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (customer_id,),
                fetch="one",
            )
            if latest:
                return latest["conversation_id"], latest["thread_id"]

        created = create_customer_conversation(customer_id)
        return created["conversation_id"], created["thread_id"]

    if role == "owner":
        if req_tid:
            row = execute_query(
                """
                SELECT conversation_id, thread_id
                FROM conversations
                WHERE thread_id = %s AND role_scope = 'owner' AND channel = %s
                """,
                (req_tid, channel),
                fetch="one",
            )
            if row:
                return row["conversation_id"], row["thread_id"]

        tid = str(uuid.uuid4())
        with db_transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO conversations
                        (thread_id, customer_id, channel, role_scope, title)
                    VALUES (%s, NULL, %s, 'owner', 'Owner Session')
                    """,
                    (tid, channel),
                )
                return cur.lastrowid, tid

    # Public anonymous visitor: NEVER allow access to customer/owner threads
    if req_tid:
        row = execute_query(
            """
            SELECT conversation_id, thread_id
            FROM conversations
            WHERE thread_id = %s AND customer_id IS NULL AND role_scope = 'public'
            """,
            (req_tid,),
            fetch="one",
        )
        if row:
            return row["conversation_id"], row["thread_id"]

    tid = str(uuid.uuid4())
    with db_transaction() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO conversations
                    (thread_id, customer_id, channel, role_scope, title)
                VALUES (%s, NULL, 'web', 'public', 'Public Enquiry')
                """,
                (tid,),
            )
            return cur.lastrowid, tid


def get_conversation_messages(conversation_id: int, limit: int = 30) -> list[dict]:
    rows = execute_query(
        """
        SELECT message_id, sender_role, content, metadata_json, created_at
        FROM conversation_messages
        WHERE conversation_id = %s
        ORDER BY message_id DESC
        LIMIT %s
        """,
        (conversation_id, limit),
        fetch="all",
    )
    rows.reverse()
    for row in rows:
        if isinstance(row.get("metadata_json"), str):
            row["metadata"] = json.loads(row["metadata_json"])
        else:
            row["metadata"] = row.get("metadata_json")
        row.pop("metadata_json", None)
        if row.get("created_at") is not None:
            row["created_at"] = row["created_at"].isoformat()
    return rows


def append_conversation_message(
    conversation_id: int,
    sender_role: str,
    content: str,
    metadata: Optional[dict] = None,
    *,
    update_title: Optional[str] = None,
) -> dict:
    meta_json = json.dumps(metadata, default=str) if metadata is not None else None
    with db_transaction() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO conversation_messages
                    (conversation_id, sender_role, content, metadata_json)
                VALUES (%s, %s, %s, %s)
                """,
                (conversation_id, sender_role, content, meta_json),
            )
            msg_id = cur.lastrowid
            if update_title:
                cur.execute(
                    """
                    UPDATE conversations
                    SET title = %s, updated_at = CURRENT_TIMESTAMP
                    WHERE conversation_id = %s AND (title IS NULL OR title IN ('New Chat', 'Public Enquiry'))
                    """,
                    (update_title[:80], conversation_id),
                )
            else:
                cur.execute(
                    "UPDATE conversations SET updated_at = CURRENT_TIMESTAMP WHERE conversation_id = %s",
                    (conversation_id,),
                )
            cur.execute(
                "SELECT created_at FROM conversation_messages WHERE message_id = %s",
                (msg_id,),
            )
            created_at = cur.fetchone()["created_at"].isoformat()

    return {
        "message_id": msg_id,
        "sender_role": sender_role,
        "content": content,
        "metadata": metadata,
        "created_at": created_at,
    }
