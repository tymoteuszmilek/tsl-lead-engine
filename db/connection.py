import atexit
import queue
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import psycopg
from psycopg.rows import dict_row

from config import get_env

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_POOL_MAX = 10
_IDLE_CHECK_SECONDS = 25.0
_pool: queue.LifoQueue[tuple[psycopg.Connection, float]] = queue.LifoQueue(maxsize=_POOL_MAX)


def _open_new_conn() -> psycopg.Connection:
    db_url = get_env("DATABASE_URL")
    return psycopg.connect(
        db_url,
        row_factory=dict_row,
        connect_timeout=10,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=3,
    )


def _borrow_conn() -> psycopg.Connection:
    now = time.monotonic()
    while True:
        try:
            conn, last_used = _pool.get_nowait()
        except queue.Empty:
            return _open_new_conn()

        if conn.closed or conn.broken:
            try:
                conn.close()
            except Exception:
                pass
            continue

        if (now - last_used) > _IDLE_CHECK_SECONDS:
            try:
                conn.execute("SELECT 1")
                conn.rollback()
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                continue
        return conn


def _return_conn(conn: psycopg.Connection, broken: bool) -> None:
    if broken or conn.closed or conn.broken:
        try:
            conn.close()
        except Exception:
            pass
        return
    try:
        _pool.put_nowait((conn, time.monotonic()))
    except queue.Full:
        try:
            conn.close()
        except Exception:
            pass


def _close_all() -> None:
    while True:
        try:
            conn, _ = _pool.get_nowait()
            conn.close()
        except queue.Empty:
            break
        except Exception:
            pass


atexit.register(_close_all)


@contextmanager
def get_conn() -> Iterator[psycopg.Connection]:
    conn = _borrow_conn()
    broken = False
    try:
        yield conn
        if not conn.closed:
            conn.commit()
    except BaseException:
        if not conn.closed:
            try:
                conn.rollback()
            except Exception:
                broken = True
        if conn.closed or conn.broken:
            broken = True
        raise
    finally:
        _return_conn(conn, broken=broken)


def init_db() -> None:
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    with get_conn() as conn:
        conn.execute(schema_sql)
    print("OK: Schemat PostgreSQL (companies, script_versions, call_logs, usage_logs) utworzony.")


if __name__ == "__main__":
    init_db()