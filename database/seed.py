import json
import logging
from pathlib import Path
from typing import Optional

from argon2 import PasswordHasher

import config
from database.connection import apply_schema, db_transaction

log = logging.getLogger("city_computers")
_ph = PasswordHasher()

CATEGORY_DEFINITIONS = {
    "laptops": (
        "Laptops",
        "Portable personal, business, creator, and gaming laptops (sample catalogue).",
    ),
    "computer_accessories": (
        "Computer accessories",
        "Mice, mechanical keyboards, USB-C multiport hubs, and external SSDs.",
    ),
    "printers": (
        "Printers",
        "Home and office monochrome laser, color ink-tank, and duplex printers.",
    ),
    "cctv_cameras": (
        "CCTV cameras",
        "Indoor Wi-Fi domes, outdoor PoE bullets, and PTZ surveillance cameras.",
    ),
}


def seed_catalogue(catalogue_path: Optional[Path] = None) -> int:
    """Idempotently load product categories, products, and initial inventory."""
    path = catalogue_path or config.SAMPLE_CATALOGUE_PATH
    data = json.loads(path.read_text(encoding="utf-8"))
    products_by_cat = data.get("products", {})
    seeded_count = 0

    with db_transaction() as conn:
        with conn.cursor() as cur:
            category_ids: dict[str, int] = {}
            for slug, (name, desc) in CATEGORY_DEFINITIONS.items():
                cur.execute(
                    """
                    INSERT INTO product_categories (slug, name, description)
                    VALUES (%s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        name = VALUES(name),
                        description = VALUES(description)
                    """,
                    (slug, name, desc),
                )
                cur.execute(
                    "SELECT category_id FROM product_categories WHERE slug = %s",
                    (slug,),
                )
                category_ids[slug] = cur.fetchone()["category_id"]

            for slug, items in products_by_cat.items():
                cat_id = category_ids[slug]
                for item in items:
                    product_id = item["product_id"]
                    specs = {
                        k: v
                        for k, v in item.items()
                        if k
                        not in {
                            "product_id",
                            "sku",
                            "brand",
                            "model",
                            "price",
                            "available_stock",
                            "warranty",
                        }
                    }
                    cur.execute(
                        """
                        INSERT INTO products
                            (product_id, category_id, sku, brand, model, price, warranty, specs_json, is_active)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1)
                        ON DUPLICATE KEY UPDATE
                            category_id = VALUES(category_id),
                            sku = VALUES(sku),
                            brand = VALUES(brand),
                            model = VALUES(model),
                            price = VALUES(price),
                            warranty = VALUES(warranty),
                            specs_json = VALUES(specs_json)
                        """,
                        (
                            product_id,
                            cat_id,
                            item["sku"],
                            item["brand"],
                            item["model"],
                            item["price"],
                            item["warranty"],
                            json.dumps(specs),
                        ),
                    )
                    # Only insert stock if inventory row does not yet exist
                    cur.execute(
                        """
                        INSERT IGNORE INTO inventory (product_id, stock_qty, low_stock_threshold)
                        VALUES (%s, %s, %s)
                        """,
                        (
                            product_id,
                            int(item["available_stock"]),
                            config.LOW_STOCK_THRESHOLD,
                        ),
                    )
                    seeded_count += 1

    log.info("Seeded %d products into MySQL catalogue.", seeded_count)
    return seeded_count


def seed_demo_accounts_and_repairs() -> None:
    """Seed demo customer/technician accounts and sample repair tickets if empty."""
    with db_transaction() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM customers")
            if cur.fetchone()["cnt"] == 0:
                demo_users = [
                    (
                        "Aarav Sharma",
                        "aarav@example.com",
                        _ph.hash("Customer@123"),
                        "+91-9876543210",
                        "customer",
                        1,
                    ),
                    (
                        "Meera Nair",
                        "meera@example.com",
                        _ph.hash("Customer@123"),
                        "+91-9876543211",
                        "customer",
                        0,
                    ),
                    (
                        "Rajesh Tech",
                        "tech@citycomputers.local",
                        _ph.hash("TechAdmin@123"),
                        "+91-9876500001",
                        "technician",
                        0,
                    ),
                ]
                cur.executemany(
                    """
                    INSERT INTO customers
                        (name, email, password_hash, phone, role, marketing_consent)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    demo_users,
                )

            cur.execute("SELECT COUNT(*) AS cnt FROM repairs")
            if cur.fetchone()["cnt"] == 0:
                cur.execute(
                    "SELECT customer_id FROM customers WHERE email = %s",
                    ("aarav@example.com",),
                )
                aarav = cur.fetchone()
                cur.execute(
                    "SELECT customer_id FROM customers WHERE email = %s",
                    ("meera@example.com",),
                )
                meera = cur.fetchone()
                if aarav and meera:
                    cur.executemany(
                        """
                        INSERT INTO repairs
                            (repair_code, customer_id, device_name, issue_description, status, technician_notes, estimated_cost)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        [
                            (
                                "REP-7A9C-41B2",
                                aarav["customer_id"],
                                "NovaPC ProWork 14",
                                "USB-C charging port intermittent connection",
                                "IN_REPAIR",
                                "Replaced DC-in board; running 24h charge stability test.",
                                1800.00,
                            ),
                            (
                                "REP-5D2E-88K4",
                                meera["customer_id"],
                                "OptiPage InkTank Smart 420",
                                "Paper feed roller slipping on thick stock",
                                "DIAGNOSING",
                                "Inspecting pickup roller assembly.",
                                750.00,
                            ),
                        ],
                    )


def initialize_database() -> int:
    """Create tables if needed and seed demo catalogue and repair records."""
    apply_schema()
    count = seed_catalogue()
    seed_demo_accounts_and_repairs()
    return count


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    total = initialize_database()
    print(f"Database initialized successfully ({total} products seeded).")
