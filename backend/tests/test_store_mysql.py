"""MySQL 任务登记簿的离线序列化测试。"""

from backend.app.tasks.store_mysql import MySQLThreadStore


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.rowcount = len(self.rows)
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        return None

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


class FakeConnection:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.executed = []
        self.cursors = []

    def cursor(self, **_kwargs):
        self.last_cursor = FakeCursor(self.rows)
        self.cursors.append(self.last_cursor)
        return self.last_cursor

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        return self.cursor()

    def commit(self):
        return None

    def rollback(self):
        return None

    def close(self):
        return None


class FakePool:
    def __init__(self, rows=None):
        self.connection_obj = FakeConnection(rows)

    def connection(self):
        return self.connection_obj


ROW = {
    "thread_id": "abc123",
    "source": "/tmp/a.pdf",
    "name": "a.pdf",
    "review_mode": "single",
    "source_text": "全文",
    "status": "done",
    "gate_payload": None,
    "report": {"grade": "pass"},
    "error": "",
    "created_at": 1.0,
}


def test_mysql_store_serializes_json_and_restores_record(monkeypatch):
    pool = FakePool([ROW])
    store = MySQLThreadStore.__new__(MySQLThreadStore)
    store._pool = pool
    store._lock = __import__("threading").Lock()

    record = store.get("abc123")
    assert record is not None
    assert record.report == {"grade": "pass"}

    store.update("abc123", report={"grade": "fail"}, gate_payload={"high_risks": []})
    serialized = []
    for cursor in pool.connection_obj.cursors:
        for _sql, params in cursor.executed:
            if params:
                serialized.extend(value for value in params if isinstance(value, str) and value.startswith(("{", "[")))
    for _sql, params in pool.connection_obj.executed:
        if params:
            serialized.extend(value for value in params if isinstance(value, str) and value.startswith(("{", "[")))
    assert sorted(serialized) == sorted(['{"high_risks": []}', '{"grade": "fail"}'])
