import json
import logging
import queue
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

import pymysql
from pymysql.cursors import DictCursor

import config

log = logging.getLogger("city_computers")

_POOL_SIZE = 10
_pool_lock = threading.Lock()
_pool: Optional[queue.LifoQueue] = None


def _create_raw_connection() -> pymysql.connections.Connection:
    return pymysql.connect(
        host=config.DB_HOST,
        port=config.DB_PORT,
        user=config.DB_USER,
        password=config.DB_PASSWORD,
        database=config.DB_NAME,
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=False,
        connect_timeout=10,
        read_timeout=20,
        write_timeout=20,
    )


def _get_pool() -> queue.LifoQueue:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = queue.LifoQueue(maxsize=_POOL_SIZE)
    return _pool


@contextmanager
def db_connection() -> Iterator[pymysql.connections.Connection]:
    """Borrow a pooled MySQL connection with health ping and safe return."""
    pool = _get_pool()
    conn: Optional[pymysql.connections.Connection] = None
    try:
        try:
            conn = pool.get_nowait()
            conn.ping(reconnect=False)
        except queue.Empty:
            conn = _create_raw_connection()
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            conn = _create_raw_connection()

        yield conn
    finally:
        if conn is not None:
            try:
                if not conn.open:
                    return
                conn.rollback()
                pool.put_nowait(conn)
            except queue.Full:
                conn.close()
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass


@contextmanager
def db_transaction() -> Iterator[pymysql.connections.Connection]:
    """Execute database operations inside an explicit ACID transaction."""
    with db_connection() as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise


def execute_query(
    sql: str,
    params: tuple | list | dict | None = None,
    *,
    fetch: str = "all",
) -> Any:
    """Run a parameterized read-only query and return dict rows."""
    with db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return list(cur.fetchall())
            return None


def apply_schema(schema_path: Optional[Path] = None) -> None:
    """Apply DDL statements from schema.sql idempotently."""
    target = schema_path or (Path(__file__).resolve().parent / "schema.sql")
    sql_text = target.read_text(encoding="utf-8")

    # Strip single-line SQL comments and split statements safely
    lines = [
        line for line in sql_text.splitlines() if not line.strip().startswith("--")
    ]
    statements = [stmt.strip() for stmt in "\n".join(lines).split(";") if stmt.strip()]

    with db_transaction() as conn:
        with conn.cursor() as cur:
            for stmt in statements:
                cur.execute(stmt)

            # Safe idempotent column migrations for pre-existing tables
            cur.execute("SHOW COLUMNS FROM orders LIKE 'status'")
            status_col = cur.fetchone()
            if status_col and "COLLECTED" not in str(status_col.get("Type", "")):
                cur.execute(
                    """
                    ALTER TABLE orders
                    MODIFY COLUMN status ENUM('PENDING', 'ACCEPTED', 'COLLECTED', 'REJECTED', 'CANCELLED')
                    NOT NULL DEFAULT 'PENDING'
                    """
                )

            migrations = [
                (
                    "orders",
                    "original_booking_date",
                    "ALTER TABLE orders ADD COLUMN original_booking_date DATE NULL AFTER total_amount",
                ),
                (
                    "orders",
                    "pickup_date",
                    "ALTER TABLE orders ADD COLUMN pickup_date DATE NULL AFTER original_booking_date",
                ),
                (
                    "orders",
                    "collected_at",
                    "ALTER TABLE orders ADD COLUMN collected_at DATETIME NULL AFTER pickup_date",
                ),
                (
                    "orders",
                    "cancelled_at",
                    "ALTER TABLE orders ADD COLUMN cancelled_at DATETIME NULL AFTER collected_at",
                ),
                (
                    "orders",
                    "cancellation_type",
                    "ALTER TABLE orders ADD COLUMN cancellation_type ENUM('CUSTOMER', 'AUTOMATIC') NULL AFTER cancelled_at",
                ),
                (
                    "orders",
                    "cancellation_reason",
                    "ALTER TABLE orders ADD COLUMN cancellation_reason VARCHAR(500) NULL AFTER cancellation_type",
                ),
                (
                    "orders",
                    "stock_deducted",
                    "ALTER TABLE orders ADD COLUMN stock_deducted TINYINT(1) NOT NULL DEFAULT 0 AFTER cancellation_reason",
                ),
                (
                    "orders",
                    "stock_restored",
                    "ALTER TABLE orders ADD COLUMN stock_restored TINYINT(1) NOT NULL DEFAULT 0 AFTER stock_deducted",
                ),
                (
                    "orders",
                    "booked_by_owner",
                    "ALTER TABLE orders ADD COLUMN booked_by_owner TINYINT(1) NOT NULL DEFAULT 0 AFTER telegram_message_id",
                ),
                (
                    "repairs",
                    "notification_status",
                    "ALTER TABLE repairs ADD COLUMN notification_status ENUM('NONE', 'PENDING', 'SENT', 'FAILED') NOT NULL DEFAULT 'NONE' AFTER estimated_cost",
                ),
            ]
            for table_name, col_name, alter_sql in migrations:
                cur.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM INFORMATION_SCHEMA.COLUMNS
                    WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s
                    """,
                    (config.DB_NAME, table_name, col_name),
                )
                if cur.fetchone()["cnt"] == 0:
                    cur.execute(alter_sql)

            index_migrations = [
                ("orders", "idx_orders_pickup_status", "ALTER TABLE orders ADD INDEX idx_orders_pickup_status (status, pickup_date)"),
                ("orders", "idx_orders_cancelled_at", "ALTER TABLE orders ADD INDEX idx_orders_cancelled_at (status, cancelled_at)"),
            ]
            for table_name, idx_name, idx_sql in index_migrations:
                cur.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM INFORMATION_SCHEMA.STATISTICS
                    WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND INDEX_NAME = %s
                    """,
                    (config.DB_NAME, table_name, idx_name),
                )
                if cur.fetchone()["cnt"] == 0:
                    cur.execute(idx_sql)

            cur.execute("UPDATE orders SET original_booking_date = DATE(created_at) WHERE original_booking_date IS NULL")
            cur.execute(
                "UPDATE orders SET stock_deducted = 1 WHERE status IN ('ACCEPTED', 'COLLECTED') AND stock_deducted = 0"
            )
    log.info("MySQL schema verified (%d statements).", len(statements))


def log_audit(
    actor_type: str,
    actor_id: Optional[str],
    action: str,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    details: Optional[dict] = None,
    status: str = "SUCCESS",
    conn: Optional[pymysql.connections.Connection] = None,
) -> None:
    """Persist an audit trail entry; never raise if audit logging fails."""
    sql = """
        INSERT INTO audit_logs
            (actor_type, actor_id, action, target_type, target_id, details_json, status)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
    """
    payload = json.dumps(details, default=str) if details is not None else None
    params = (actor_type, actor_id, action, target_type, target_id, payload, status)
    try:
        if conn is not None:
            with conn.cursor() as cur:
                cur.execute(sql, params)
        else:
            with db_transaction() as tx_conn:
                with tx_conn.cursor() as cur:
                    cur.execute(sql, params)
    except Exception:
        log.exception("Failed to write audit log action=%s", action)
