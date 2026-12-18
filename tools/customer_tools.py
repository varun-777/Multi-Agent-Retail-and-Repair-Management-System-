import json
import logging
import threading
from typing import Literal

import chromadb
from langchain.tools import ToolRuntime, tool

import config

log = logging.getLogger("city_computers")

CITY_COMPUTERS_INFO = {
    "shop_name": "City Computers",
    "address": "Besides BATA SHOWROOM, 8-24-163/2, Main Rd, Innespeta, Rajamahendravaram, Andhra Pradesh 533101",
    "phone": "+9199491 64777",
    "support_email": config.OWNER_EMAIL or "support@citycomputers.local",
    "hours": {
        "monday_to_saturday": "10:00 AM to 8:30 PM",
        "sunday": "11:00 AM to 6:00 PM",
    },
    "warranty": "All products carry manufacturer or City Computers demo warranty as listed per SKU. Retain your invoice for warranty claims.",
    "repair_policy": "Free initial hardware diagnostics for laptops, desktops, and printers. Repairs go through RECEIVED -> DIAGNOSING -> WAITING_PARTS -> IN_REPAIR -> TESTING -> COMPLETED -> PICKED_UP stages, with automatic email notification upon completion.",
    "returns": "Unopened accessories may be exchanged within 7 days with original packaging and invoice. Laptops, printers, and CCTV hardware follow DOA/warranty service terms.",
}

CITY_COMPUTERS_FAQS = {
    "hours": "City Computers is open Monday to Saturday from 10:00 AM to 8:30 PM, and Sunday from 11:00 AM to 6:00 PM.",
    "location": "City Computers is located Besides BATA SHOWROOM, 8-24-163/2, Main Rd, Innespeta, Rajamahendravaram, Andhra Pradesh 533101.",
    "payment": "We accept UPI, credit/debit cards, net banking, and cash at store pickup. All online customer orders require owner approval before confirmation.",
    "delivery": "There is no physical delivery avaialble,should pickup from the store only.",
    "warranty": "Warranty varies by product (typically 1 to 3 years). Please keep your order invoice; our staff assists with warranty claims.",
    "returns": "Unopened accessories can be exchanged within 7 days with original packaging and invoice. Laptops, printers, and CCTV cameras are covered under DOA replacement within 48 hours and standard warranty thereafter.",
    "repairs": "We repair laptops, desktops, printers, and CCTV NVRs. Log in and share your Repair ID (for example REP-XXXX-XXXX) to check live progress; you automatically receive an email when your repair is COMPLETED.",
    "order_approval": "Once you submit an order while logged in, it enters PENDING status and is reviewed by the store owner. Stock is confirmed and deducted only upon owner acceptance.",
    "promotions": "Logged-in customers who opt into promotional emails receive exclusive City Computers deals and seasonal printer/laptop offers.",
}

_chroma_lock = threading.Lock()
_faq_collection = None


def _get_faq_collection():
    global _faq_collection
    if _faq_collection is None:
        with _chroma_lock:
            if _faq_collection is None:
                config.CHROMA_DIR.mkdir(parents=True, exist_ok=True)
                client = chromadb.PersistentClient(path=str(config.CHROMA_DIR))
                col = client.get_or_create_collection(
                    name="city_computers_faq")
                col.upsert(
                    ids=list(CITY_COMPUTERS_FAQS.keys()),
                    documents=list(CITY_COMPUTERS_FAQS.values()),
                )
                _faq_collection = col
    return _faq_collection


@tool
def search_shop_faqs(query: str, runtime: ToolRuntime, top_k: int = 3) -> str:
    """Search City Computers verified store FAQs and policies (hours, delivery, warranty, returns, repairs, ordering).

    Args:
        query: Customer question or keywords to search.
        top_k: Number of matching FAQ entries to return (1 to 5).
    """
    clean_query = (query or "").strip()
    if not clean_query:
        return json.dumps({"ok": False, "error": "Search query cannot be empty."})

    k = max(1, min(int(top_k), 5))
    try:
        col = _get_faq_collection()
        results = col.query(query_texts=[clean_query], n_results=k)
        ids = results.get("ids", [[]])[0]
        docs = results.get("documents", [[]])[0]
        matches = [
            {"topic": topic, "answer": doc}
            for topic, doc in zip(ids, docs)
        ]
        return json.dumps({"ok": True, "matches": matches})
    except Exception:
        log.exception(
            "ChromaDB FAQ query failed; falling back to keyword match")
        lower_q = clean_query.lower()
        fallback = [
            {"topic": key, "answer": val}
            for key, val in CITY_COMPUTERS_FAQS.items()
            if any(word in val.lower() or word in key for word in lower_q.split())
        ][:k]
        if not fallback:
            fallback = [
                {"topic": key, "answer": val}
                for key, val in list(CITY_COMPUTERS_FAQS.items())[:k]
            ]
        return json.dumps({"ok": True, "matches": fallback})


@tool
def get_business_info(
    runtime: ToolRuntime,
    topic: Literal[
        "all", "hours", "location", "contact", "payment", "delivery", "warranty", "repair_policy", "returns"
    ] = "all",
) -> str:
    """Retrieve verified City Computers business details such as shop hours, address, phone, payment, delivery, warranty, or return policy.

    Args:
        topic: Which policy or business info section to retrieve.
    """
    if topic == "all":
        return json.dumps({"ok": True, "info": CITY_COMPUTERS_INFO})
    if topic == "contact":
        return json.dumps(
            {
                "ok": True,
                "info": {
                    "shop_name": CITY_COMPUTERS_INFO["shop_name"],
                    "address": CITY_COMPUTERS_INFO["address"],
                    "phone": CITY_COMPUTERS_INFO["phone"],
                    "support_email": CITY_COMPUTERS_INFO["support_email"],
                },
            }
        )
    value = CITY_COMPUTERS_INFO.get(topic)
    if value is None:
        return json.dumps({"ok": False, "error": f"Unknown business info topic '{topic}'."})
    return json.dumps({"ok": True, "topic": topic, "info": value})
