from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.engine import Engine

from allbrain.storage import database


@pytest.fixture(autouse=True)
def _no_pgoptions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PGOPTIONS", raising=False)


@pytest.fixture
def engine_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record the create_engine arguments; only SQLite gets a real engine, PostgreSQL needs a driver for one."""
    calls: list[dict[str, Any]] = []
    real_create_engine = database.create_engine

    def recording_create_engine(url: str, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return real_create_engine(url, **kwargs) if url.startswith("sqlite") else object()

    monkeypatch.setattr(database, "create_engine", recording_create_engine)
    return calls


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("", "-c timezone=UTC"),
        ("?options=-c%20statement_timeout%3D5000", "-c statement_timeout=5000 -c timezone=UTC"),
        ("?options=-c%20a%3D1&options=-c%20b%3D2", "-c a=1 -c b=2 -c timezone=UTC"),
    ],
)
def test_postgres_connects_in_utc_and_keeps_url_options(
    engine_calls: list[dict[str, Any]], query: str, expected: str
) -> None:
    database.create_engine_for_url(f"postgresql+psycopg://u:p@localhost:5432/db{query}")
    assert engine_calls[0]["connect_args"] == {"options": expected}


def test_postgres_uses_pgoptions_when_url_has_no_options(
    engine_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=5000")
    database.create_engine_for_url("postgresql+psycopg://u:p@localhost:5432/db")
    assert engine_calls[0]["connect_args"] == {"options": "-c statement_timeout=5000 -c timezone=UTC"}


def test_postgres_ignores_blank_pgoptions(engine_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PGOPTIONS", "   ")
    database.create_engine_for_url("postgresql+psycopg://u:p@localhost:5432/db")
    assert engine_calls[0]["connect_args"] == {"options": "-c timezone=UTC"}


def test_postgres_url_options_win_over_pgoptions(
    engine_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=9999")
    database.create_engine_for_url("postgresql+psycopg://u:p@localhost:5432/db?options=-c%20statement_timeout%3D5000")
    assert engine_calls[0]["connect_args"] == {"options": "-c statement_timeout=5000 -c timezone=UTC"}


def test_sqlite_gets_no_options(engine_calls: list[dict[str, Any]]) -> None:
    engine = database.create_engine_for_url("sqlite:///:memory:")
    assert "options" not in engine_calls[0]["connect_args"]
    assert isinstance(engine, Engine)
