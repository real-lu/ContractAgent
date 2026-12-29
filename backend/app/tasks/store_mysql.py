"""MySQL 持久化：任务登记簿 + LangGraph checkpoint 运行时。"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from typing import Any

from dbutils.pooled_db import PooledDB
from langgraph.checkpoint.mysql.pymysql import PyMySQLSaver
import pymysql

from backend.app.config import settings
from backend.app.tasks.store import TaskRecord, new_thread_id


_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS contract_tasks (
    thread_id    VARCHAR(32) PRIMARY KEY,
    source       TEXT NOT NULL,
    name         TEXT NOT NULL,
    review_mode  VARCHAR(16) NOT NULL DEFAULT 'single',
    source_text  LONGTEXT NOT NULL,
    status       VARCHAR(24) NOT NULL DEFAULT 'pending',
    gate_payload JSON NULL,
    report       JSON NULL,
    error        TEXT NOT NULL,
    created_at   DOUBLE NOT NULL,
    updated_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_FIELD_COLUMNS: dict[str, str] = {
    "source": "source",
    "name": "name",
    "review_mode": "review_mode",
    "source_text": "source_text",
    "status": "status",
    "gate_payload": "gate_payload",
    "report": "report",
    "error": "error",
}
_SELECT_COLUMNS = (
    "thread_id, source, name, review_mode, source_text, status, "
    "gate_payload, report, error, created_at"
)


def _mysql_pool(database_url: str):
    """从 mysql:// 连接串建 PyMySQL 连接池；连接都是 autocommit + dict cursor。"""
    if not database_url:
        raise ValueError("缺少 DATABASE_URL（.env 未配置 MySQL 连接串）")
    options = PyMySQLSaver.parse_conn_string(database_url)
    unix_socket = options.pop("unix_socket", None)
    return PooledDB(
        creator=lambda **kwargs: __import__("pymysql").connect(
            **options,
            **({"unix_socket": unix_socket} if unix_socket else {}),
            **kwargs,
            autocommit=True,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
        ),
        mincached=1,
        maxcached=4,
        maxconnections=8,
        blocking=True,
    )


class MySQLThreadStore:
    """MySQL 版任务登记簿，接口与进程内 ThreadStore 一致。"""

    def __init__(self, pool) -> None:
        self._pool = pool
        self._lock = threading.Lock()
        self._ensure_table()

    @contextmanager
    def _connection(self):
        connection = self._pool.connection()
        try:
            yield connection
        finally:
            connection.close()

    def _ensure_table(self) -> None:
        """幂等建表；老库缺 review_mode 时补列。"""
        with self._connection() as conn, conn.cursor() as cursor:
            cursor.execute(_TABLE_DDL)
            cursor.execute(
                "SELECT COUNT(*) AS n FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'contract_tasks' "
                "AND COLUMN_NAME = 'review_mode'"
            )
            if int(cursor.fetchone()["n"]) == 0:
                cursor.execute(
                    "ALTER TABLE contract_tasks ADD COLUMN review_mode "
                    "VARCHAR(16) NOT NULL DEFAULT 'single'"
                )

    @staticmethod
    def _row_to_record(row: dict) -> TaskRecord:
        """MySQL JSON 列会返回字符串，这里还原成 dict；空值保持 None。"""
        for key in ("gate_payload", "report"):
            value = row.get(key)
            row[key] = json.loads(value) if isinstance(value, str) else value
        return TaskRecord(**row)

    def create(self, source: str) -> TaskRecord:
        record = TaskRecord(thread_id=new_thread_id(), source=source, name=source)
        with self._connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO contract_tasks "
                "(thread_id, source, name, review_mode, status, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    record.thread_id,
                    record.source,
                    record.name,
                    record.review_mode,
                    record.status,
                    record.created_at,
                ),
            )
        return record

    def get(self, thread_id: str) -> TaskRecord | None:
        with self._connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                f"SELECT {_SELECT_COLUMNS} FROM contract_tasks WHERE thread_id = %s",
                (thread_id,),
            )
            row = cursor.fetchone()
        return self._row_to_record(row) if row else None

    def update(self, thread_id: str, **changes: Any) -> TaskRecord | None:
        unknown = set(changes) - set(_FIELD_COLUMNS)
        if unknown:
            raise KeyError(f"MySQLThreadStore 不支持的字段: {sorted(unknown)}")
        if not changes:
            return self.get(thread_id)
        assignments = []
        values: list[Any] = []
        for field, value in changes.items():
            assignments.append(f"{_FIELD_COLUMNS[field]} = %s")
            values.append(json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value)
        values.append(thread_id)
        with self._connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                f"UPDATE contract_tasks SET {', '.join(assignments)} WHERE thread_id = %s",
                values,
            )
        return self.get(thread_id)

    def list_records(self) -> list[TaskRecord]:
        with self._connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                f"SELECT {_SELECT_COLUMNS} FROM contract_tasks ORDER BY created_at DESC"
            )
            rows = cursor.fetchall()
        return [self._row_to_record(row) for row in rows]

    def delete(self, thread_id: str) -> bool:
        with self._connection() as conn, conn.cursor() as cursor:
            affected = cursor.execute(
                "DELETE FROM contract_tasks WHERE thread_id = %s", (thread_id,)
            )
        return int(affected or 0) > 0

    def clear(self) -> None:
        with self._connection() as conn, conn.cursor() as cursor:
            cursor.execute("DELETE FROM contract_tasks")

    def mark_interrupted(self, reason: str = "") -> int:
        reason = reason or "服务重启中断, 请重新上传"
        with self._connection() as conn, conn.cursor() as cursor:
            affected = cursor.execute(
                "UPDATE contract_tasks SET status = 'error', error = %s "
                "WHERE status IN ('pending', 'processing')",
                (reason,),
            )
        return int(affected or 0)

    def ping(self) -> bool:
        try:
            with self._connection() as conn, conn.cursor() as cursor:
                cursor.execute("SELECT 1")
            return True
        except Exception:
            return False


class MySQLPersistence:
    """共享连接池上的任务登记簿 + 审批检查点。"""

    def __init__(self, database_url: str | None = None) -> None:
        url = database_url or settings.database_url
        if not url:
            raise ValueError("缺少 DATABASE_URL（.env 未配置 MySQL 连接串）")
        self.pool = _mysql_pool(url)
        self.store = MySQLThreadStore(self.pool)
        self.checkpointer = PyMySQLSaver(self.pool.connection)
        self.checkpointer.setup()

    def close(self) -> None:
        self.pool.close()
