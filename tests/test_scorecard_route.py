"""The Live Scorecard served by the bot (operator 2026-11-07): private key, read-only, one SQL."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.dashboard.scorecard as scorecard
from app.main import create_app
from tests.conftest import make_settings


def _client(tmp_path: Path, **values) -> TestClient:
    return TestClient(create_app(settings=make_settings(tmp_path, **values), enable_background_jobs=False))


@pytest.fixture(autouse=True)
def _fresh_cache():
    scorecard._cache.update(at=0.0, body=None)
    yield
    scorecard._cache.update(at=0.0, body=None)


def test_off_without_a_token(tmp_path: Path) -> None:
    client = _client(tmp_path)
    assert client.get("/scorecard").status_code == 404
    assert client.get("/scorecard/data", params={"key": ""}).status_code == 404


def test_the_page_needs_the_right_key(tmp_path: Path) -> None:
    client = _client(tmp_path, scorecard_token="s3cret-key")
    assert client.get("/scorecard", params={"key": "wrong"}).status_code == 404
    assert client.get("/scorecard/data", params={"key": "wrong"}).status_code == 403
    page = client.get("/scorecard", params={"key": "s3cret-key"})
    assert page.status_code == 200 and "AlgoBot Live Scorecard" in page.text
    assert page.text.startswith("<!doctype html>") and page.headers["cache-control"] == "no-store"
    assert "startHosted" in page.text  # the page polls the bot when served here


def test_the_data_needs_postgres(tmp_path: Path) -> None:
    client = _client(tmp_path, scorecard_token="k")
    assert client.get("/scorecard/data", params={"key": "k"}).status_code == 503  # tests run on SQLite


def test_the_sql_is_the_pages_own_query() -> None:
    sql = scorecard.scorecard_sql()
    assert sql.startswith("select json_build_object('now', now()")
    assert "from runtime_state where state_key='etoro_live:scorecard'" in sql
    assert '\\"' not in sql and "like '%\"paper_only\": true%'" in sql  # JS escapes undone
    assert sql.rstrip().endswith("as d;")
    # 2026-12-21: paper's safety events too (a paper close the ledger missed went unseen a week).
    paper = sql[sql.index("'paper_events'"):]
    for event in (
        "kill_switch_emergency_stop",
        "unprotected_position_flattened",
        "unprotected_position_flatten_failed",
        "max_hold_close_failed",
        "paper_position_closed",
        "etoro_live_exit_copy_detached",
        "etoro_live_spy_reserve_failed",
    ):
        assert f"'{event}'" in paper


class _Cursor:
    def __init__(self, calls, row):
        self.calls, self.row = calls, row

    def execute(self, sql, params=None):
        assert params is None  # no parameters: the driver sends the '%' patterns as written
        self.calls.append(sql)

    def fetchone(self):
        return self.row

    def close(self):
        self.calls.append("CLOSE")


class _Conn:
    def __init__(self, calls, row):
        self.calls = calls
        self.connection = SimpleNamespace(cursor=lambda: _Cursor(calls, row), rollback=lambda: calls.append("ROLLBACK"))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_postgres_runs_read_only_and_caches(tmp_path: Path) -> None:
    app = create_app(settings=make_settings(tmp_path, scorecard_token="k"), enable_background_jobs=False)
    calls: list[str] = []
    app.state.db = SimpleNamespace(is_sqlite=False, _engine=SimpleNamespace(connect=lambda: _Conn(calls, ('{"now": "t"}',))))
    client = TestClient(app)
    first = client.get("/scorecard/data", params={"key": "k"})
    # the trial's status is added when the bot's state can be read; here it cannot
    assert first.status_code == 200 and first.json() == {"d": {"now": "t"}}
    assert calls[0] == "SET TRANSACTION READ ONLY" and calls[1].startswith("SET LOCAL statement_timeout")
    assert calls[2] == scorecard.scorecard_sql() and calls[-2:] == ["CLOSE", "ROLLBACK"]
    assert client.get("/scorecard/data", params={"key": "k"}).json() == {"d": {"now": "t"}}
    assert len(calls) == 5  # the second read came from the 10-second cache


def test_the_trials_status_is_added_to_the_pages_data(tmp_path: Path) -> None:
    app = create_app(settings=make_settings(tmp_path), enable_background_jobs=False)
    request = SimpleNamespace(app=app)
    data = scorecard._with_trial({"now": "t"}, request)
    assert data == {
        "now": "t",
        "trial": {"leverage": 0, "stopped": False, "trades": 0, "result_usd": 0.0, "limit_usd": 200.0},
    }
    assert scorecard._with_trial(None, request) is None


def test_the_repo_page_matches_the_published_one() -> None:
    page = scorecard.PAGE_PATH.read_text(encoding="utf-8")
    assert "const SQL = " in page and "function startHosted()" in page


def test_the_studies_that_read_yahoo_are_closed(tmp_path: Path) -> None:
    client = _client(tmp_path, scorecard_token="k")
    for study in ("fund-trend", "turn-of-month", "earnings-drift"):
        assert client.get(f"/scorecard/{study}", params={"key": "k"}).status_code == 404


def test_the_page_states_the_leverage_rule_of_29_december() -> None:
    page = scorecard.PAGE_PATH.read_text(encoding="utf-8")
    assert "It passes a test on past prices after eToro's costs, then it is ahead over at least 30 closed practice trades, then you say yes" in page
    for old in ("provisional rule", "provisional until you confirm", "only for a strategy with 30 closed practice trades", "renderMood", "premarket:market_panel"):
        assert old not in page, old
