from contextlib import contextmanager
from fastapi.testclient import TestClient

import web.app as app_module


class _DummyResult:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row

    def fetchall(self):
        return []


class _DummyConn:
    def execute(self, sql, params=None):
        if "pending_carbon" in sql:
            return _DummyResult(
                {
                    "pending_carbon": 2,
                    "open_tasks": 1,
                    "version_tag": "v1.0",
                    "today_cost_usd": 0.05,
                    "month_cost_usd": 0.25,
                    "queue_ready_count": 3,
                    "warehouse_1a_count": 1,
                }
            )
        return _DummyResult({})


@contextmanager
def _fake_get_conn():
    yield _DummyConn()


def test_web_routes_with_mocked_db(monkeypatch):
    monkeypatch.setattr(app_module, "ensure_usage_table", lambda: None)
    monkeypatch.setattr(app_module, "ensure_settings_table", lambda: None)
    monkeypatch.setattr(app_module, "get_conn", _fake_get_conn)
    monkeypatch.setattr(app_module, "get_apify_last_limit", lambda: 50)

    with TestClient(app_module.app) as client:
        home = client.get("/")
        assert home.status_code == 200
        assert "TSL Cold Call Engine" in home.text

        state = client.get("/api/state")
        assert state.status_code == 200
        body = state.json()
        assert body["pending_carbon_count"] == 2
        assert body["queue_ready_count"] == 3
        assert body["script_version"] == "v1.0"

        bad_commit = client.post(
            "/api/calls/commit",
            json={
                "company_id": 1,
                "outcome": "INVALID_ENUM",
                "crm_status": "NEW",
                "contact_persona": "MANAGER",
            },
        )
        assert bad_commit.status_code == 422